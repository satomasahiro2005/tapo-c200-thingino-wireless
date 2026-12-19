/*
 * mtdwrite - safely rewrite the flash of a running device.
 *
 * Design rationale:
 *   - The image lives on tmpfs (i.e. RAM) and is read one erase unit at a
 *     time. No large allocation is made, so it works with little free memory,
 *     and the flash itself is never read to obtain the data.
 *   - mlockall keeps this process's own pages resident. After the rootfs has
 *     been erased, a page-in request would kill the process.
 *   - No fork / exec at all after the writing starts.
 *   - Take over the watchdog and keep feeding it. Once the supervising
 *     processes are stopped, nobody else feeds it and the device would be
 *     hard-reset in the middle of the write.
 *   - Exit is either reboot(2) or a watchdog timeout. The latter goes through
 *     neither sync nor device_shutdown, so shutdown handling has no chance to
 *     write anything back.
 *   - A block that fails is redone starting from the erase. After everything
 *     has been written, the whole range is verified once more, and anything
 *     that differs is rewritten.
 *
 * Usage:
 *   mtdwrite [options] <image> <mtd node> <offset> <length>
 *   mtdwrite [options] --range=OFF:LEN ... <image> <mtd node>
 *   mtdwrite --crc32 <file>
 *   mtdwrite --reboot
 */
#include <fcntl.h>
#include <linux/reboot.h>
#include <linux/watchdog.h>
#include <mtd/mtd-user.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <unistd.h>

#define MAXRANGE 6
#define MAXKILL 8
#define MAXUMOUNT 8

static int read_exact(int fd, void *buf, size_t n, off_t off)
{
	unsigned char *p = buf;
	while (n) {
		ssize_t r = pread(fd, p, n, off);
		if (r <= 0)
			return -1;
		p += r;
		off += r;
		n -= r;
	}
	return 0;
}

static int write_exact(int fd, const void *buf, size_t n, off_t off)
{
	const unsigned char *p = buf;
	while (n) {
		ssize_t w = pwrite(fd, p, n, off);
		if (w <= 0)
			return -1;
		p += w;
		off += w;
		n -= w;
	}
	return 0;
}

static unsigned long crc32_of(const char *path)
{
	static unsigned long tab[256];
	static int built;
	if (!built) {
		for (unsigned long i = 0; i < 256; i++) {
			unsigned long c = i;
			for (int k = 0; k < 8; k++)
				c = (c & 1) ? (0xedb88320UL ^ (c >> 1)) : (c >> 1);
			tab[i] = c;
		}
		built = 1;
	}
	int fd = open(path, O_RDONLY);
	if (fd < 0) {
		perror("open");
		return 0;
	}
	unsigned long c = 0xffffffffUL, total = 0;
	unsigned char buf[65536];
	ssize_t r;
	while ((r = read(fd, buf, sizeof(buf))) > 0) {
		for (ssize_t i = 0; i < r; i++)
			c = tab[(c ^ buf[i]) & 0xff] ^ (c >> 8);
		total += r;
	}
	close(fd);
	printf("%lu bytes crc32=%08lx\n", total, (c ^ 0xffffffffUL) & 0xffffffffUL);
	return 1;
}

static int wdfd = -1;

/* The stock kernel replaces reads of the first 512 bytes of the rootfs with a
 * RAM copy that was decrypted at boot (ENCRYPT_ROOTFS_HEADER in mtdpart.c).
 * That range cannot be verified by reading it back, so it is excluded from
 * verification with --noverify=OFF:LEN. Writes do not go through the
 * substitution. */
static unsigned long nv_off = 0, nv_len = 0;

static void wd_feed(void)
{
	if (wdfd >= 0)
		(void)!write(wdfd, "\0", 1);
}

/* Erase and write one block, then read it back and compare. Returns 0 on success. */
static int do_block(int mtdfd, int imgfd, unsigned long abs, unsigned long imgoff,
		    unsigned int esz, unsigned char *blk, unsigned char *back,
		    int verify_only)
{
	if (read_exact(imgfd, blk, esz, (off_t)imgoff) != 0) {
		fprintf(stderr, "image read failed @0x%08lx: %m\n", imgoff);
		return -1;
	}
	if (!verify_only) {
		erase_info_t lock = { abs, esz };
		ioctl(mtdfd, MEMUNLOCK, &lock);
		erase_info_t er = { abs, esz };
		if (ioctl(mtdfd, MEMERASE, &er) != 0) {
			fprintf(stderr, "erase failed @0x%08lx: %m\n", abs);
			return -1;
		}
		if (write_exact(mtdfd, blk, esz, (off_t)abs) != 0) {
			fprintf(stderr, "write failed @0x%08lx: %m\n", abs);
			return -1;
		}
	}
	if (read_exact(mtdfd, back, esz, (off_t)abs) != 0) {
		fprintf(stderr, "read-back failed @0x%08lx: %m\n", abs);
		return -1;
	}
	if (nv_len && abs < nv_off + nv_len && nv_off < abs + esz) {
		unsigned long a = nv_off > abs ? nv_off : abs;
		unsigned long b = (nv_off + nv_len) < (abs + esz) ? (nv_off + nv_len) : (abs + esz);
		memcpy(back + (a - abs), blk + (a - abs), b - a);
	}
	return memcmp(back, blk, esz) == 0 ? 0 : -1;
}

int main(int argc, char **argv)
{
	int verify_only = 0, reboot_after = 0, reset_by_wd = 0, take_wd = 0;
	int retries = 3;
	pid_t kill_pids[MAXKILL];
	int nkill = 0;
	const char *umounts[MAXUMOUNT];
	int numount = 0;
	unsigned long roff[MAXRANGE], rlen[MAXRANGE];
	int nrange = 0;
	int argi = 1;

	signal(SIGHUP, SIG_IGN);
	signal(SIGPIPE, SIG_IGN);

	if (argc == 3 && !strcmp(argv[1], "--crc32"))
		return crc32_of(argv[2]) ? 0 : 1;
	if (argc == 2 && !strcmp(argv[1], "--reboot")) {
		sync();
		reboot(LINUX_REBOOT_CMD_RESTART);
		return 1;
	}

	while (argc > argi && argv[argi][0] == '-') {
		const char *a = argv[argi];
		if (!strcmp(a, "--verify"))
			verify_only = 1;
		else if (!strcmp(a, "--stream"))
			;                            /* default; accepted for compatibility */
		else if (!strcmp(a, "--reboot-after"))
			reboot_after = 1;
		else if (!strcmp(a, "--reset-by-watchdog"))
			reset_by_wd = 1;
		else if (!strcmp(a, "--watchdog"))
			take_wd = 1;
		else if (!strncmp(a, "--noverify=", 11)) {
			char *colon = strchr(a + 11, ':');
			if (!colon) {
				fprintf(stderr, "bad syntax for --noverify=OFF:LEN\n");
				return 2;
			}
			nv_off = strtoul(a + 11, NULL, 0);
			nv_len = strtoul(colon + 1, NULL, 0);
		}
		else if (!strncmp(a, "--retries=", 10))
			retries = atoi(a + 10);
		else if (!strncmp(a, "--kill=", 7)) {
			if (nkill < MAXKILL)
				kill_pids[nkill++] = (pid_t)strtoul(a + 7, NULL, 0);
		} else if (!strncmp(a, "--umount=", 9)) {
			if (numount < MAXUMOUNT)
				umounts[numount++] = a + 9;
		} else if (!strncmp(a, "--range=", 8)) {
			char *colon = strchr((char *)a + 8, ':');
			if (!colon || nrange >= MAXRANGE) {
				fprintf(stderr, "bad syntax for --range=OFF:LEN\n");
				return 2;
			}
			roff[nrange] = strtoul(a + 8, NULL, 0);
			rlen[nrange] = strtoul(colon + 1, NULL, 0);
			nrange++;
		} else if (!strcmp(a, "--detach")) {
			if (fork() != 0)
				return 0;
			setsid();
		} else {
			fprintf(stderr, "unknown option: %s\n", a);
			return 2;
		}
		argi++;
	}

	int positional = argc - argi;
	if (!((nrange > 0 && positional == 2) || positional == 4)) {
		fprintf(stderr,
			"usage: mtdwrite [options] <image> <mtd> <offset> <length>\n"
			"       mtdwrite [options] --range=OFF:LEN ... <image> <mtd>\n"
			"       mtdwrite --crc32 <file>\n"
			"       mtdwrite --reboot\n"
			"options: --verify --reboot-after --reset-by-watchdog --watchdog\n"
			"        --retries=N --kill=PID --umount=PATH --detach --noverify=OFF:LEN\n");
		return 2;
	}

	const char *imgpath = argv[argi];
	const char *node = argv[argi + 1];
	if (nrange == 0) {
		roff[0] = strtoul(argv[argi + 2], NULL, 0);
		rlen[0] = strtoul(argv[argi + 3], NULL, 0);
		nrange = 1;
	}

	int imgfd = open(imgpath, O_RDONLY);
	if (imgfd < 0) {
		perror("open image");
		return 3;
	}
	int mtdfd = open(node, verify_only ? O_RDONLY : O_RDWR);
	if (mtdfd < 0) {
		perror("open mtd");
		return 3;
	}
	mtd_info_t info;
	if (ioctl(mtdfd, MEMGETINFO, &info) != 0) {
		perror("MEMGETINFO");
		return 3;
	}
	printf("mtd: size=%u erasesize=%u writesize=%u flags=0x%08x\n",
	       info.size, info.erasesize, info.writesize, info.flags);

	unsigned long total = 0;
	for (int i = 0; i < nrange; i++) {
		if (roff[i] % info.erasesize || rlen[i] % info.erasesize) {
			fprintf(stderr, "range %d must be aligned to the erase size %u\n", i, info.erasesize);
			return 2;
		}
		if (roff[i] + rlen[i] > info.size) {
			fprintf(stderr, "range %d exceeds the partition\n", i);
			return 2;
		}
		total += rlen[i];
		printf("range %d: 0x%08lx + %lu KB\n", i, roff[i], rlen[i] / 1024);
	}

	unsigned char *blk = malloc(info.erasesize);
	unsigned char *back = malloc(info.erasesize);
	if (!blk || !back) {
		fprintf(stderr, "out of RAM\n");
		return 4;
	}

	if (mlockall(MCL_CURRENT | MCL_FUTURE) != 0)
		perror("mlockall (continuing, but this is dangerous)");
	else
		printf("mlockall done\n");

	/* Stop the supervising processes first, then take over the watchdog. In
	 * the opposite order the watchdog would run unfed for a while and the
	 * device would be reset in the middle of the write. */
	for (int i = 0; i < nkill; i++) {
		if (kill(kill_pids[i], SIGKILL) != 0)
			fprintf(stderr, "kill %d: %m\n", (int)kill_pids[i]);
		else
			printf("stopped pid %d\n", (int)kill_pids[i]);
	}
	for (int i = 0; i < numount; i++) {
		if (umount2(umounts[i], MNT_DETACH) != 0)
			fprintf(stderr, "umount %s: %m\n", umounts[i]);
		else
			printf("detached %s\n", umounts[i]);
	}
	if (take_wd) {
		for (int i = 0; i < 200; i++) {
			wdfd = open("/dev/watchdog", O_WRONLY);
			if (wdfd >= 0)
				break;
			usleep(5000);
		}
		if (wdfd < 0) {
			perror("open /dev/watchdog");
			fprintf(stderr, "cannot take over the watchdog. Not writing\n");
			return 4;
		}
		int t = 60;
		ioctl(wdfd, WDIOC_SETTIMEOUT, &t);
		printf("took over the watchdog (timeout=%d)\n", t);
		wd_feed();
	}
	fflush(stdout);

	unsigned long done = 0, bad = 0;

	for (int ri = 0; ri < nrange; ri++) {
		for (unsigned long p = 0; p < rlen[ri]; p += info.erasesize) {
			unsigned long abs = roff[ri] + p;
			wd_feed();
			int ok = -1;
			for (int t = 0; t < (retries > 0 ? retries : 1) && ok != 0; t++) {
				if (t)
					fprintf(stderr, "retry %d @0x%08lx\n", t, abs);
				ok = do_block(mtdfd, imgfd, abs, abs, info.erasesize,
					      blk, back, verify_only);
			}
			if (ok != 0) {
				fprintf(stderr, "mismatch @0x%08lx\n", abs);
				bad++;
			} else {
				done += info.erasesize;
			}
			if ((p / info.erasesize) % 16 == 0) {
				printf("%s 0x%08lx (%lu/%lu KB)\n",
				       verify_only ? "verify" : "write", abs,
				       done / 1024, total / 1024);
				fflush(stdout);
			}
		}
		printf("range %d finished\n", ri);
		fflush(stdout);
	}

	/* After writing, verify the whole range once more and rewrite anything that differs. */
	if (!verify_only) {
		for (int pass = 0; pass < (retries > 0 ? retries : 1); pass++) {
			unsigned long still = 0;
			for (int ri = 0; ri < nrange; ri++) {
				for (unsigned long p = 0; p < rlen[ri]; p += info.erasesize) {
					unsigned long abs = roff[ri] + p;
					wd_feed();
					if (do_block(mtdfd, imgfd, abs, abs,
						     info.erasesize, blk, back, 1) == 0)
						continue;
					fprintf(stderr, "mismatch on re-verify @0x%08lx. Rewriting\n", abs);
					if (do_block(mtdfd, imgfd, abs, abs,
						     info.erasesize, blk, back, 0) != 0)
						still++;
				}
			}
			printf("re-verify pass %d: %lu blocks remaining\n", pass + 1, still);
			fflush(stdout);
			bad = still;
			if (!still)
				break;
		}
	}

	printf("done: %lu KB matched / %lu KB total / %lu bad blocks\n",
	       done / 1024, total / 1024, bad);
	fflush(stdout);

	if (verify_only)
		return bad ? 5 : 0;

	if (bad) {
		printf("not rebooting because of bad blocks\n");
		fflush(stdout);
		/* Exiting while still holding the watchdog would hard-reset the
		 * device within tens of seconds and it would boot from the broken
		 * flash. Keep feeding it to leave time to fix things by hand. */
		if (wdfd >= 0) {
			printf("continuing to feed the watchdog (fix it by hand)\n");
			fflush(stdout);
			for (;;) {
				wd_feed();
				sleep(5);
			}
		}
		return 5;
	}
	if (reset_by_wd) {
		if (wdfd < 0) {
			fprintf(stderr, "no watchdog, cannot reset\n");
			return 5;
		}
		int t = 1;
		ioctl(wdfd, WDIOC_SETTIMEOUT, &t);
		printf("resetting via watchdog (bypassing sync)\n");
		fflush(stdout);
		for (;;)
			pause();
	}
	if (reboot_after) {
		printf("rebooting\n");
		fflush(stdout);
		sync();
		reboot(LINUX_REBOOT_CMD_RESTART);
		return 1;
	}
	return 0;
}
