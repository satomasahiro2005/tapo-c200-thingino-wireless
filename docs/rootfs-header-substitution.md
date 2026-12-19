# The rootfs header that never reads back

If you write a full-chip image to a Tapo C200 V5 from a running stock system and
verify as you go, exactly one 32 KB block fails: the one at flash `0x1b0000`,
the start of the `rootfs` partition. Its first 512 bytes read back as the stock
SquashFS header (`hsqs ...`) no matter what you put there. The remaining 32256
bytes match. Retrying, erasing again, dropping caches — none of it helps.

The write is fine. The read is lying.

## What the kernel does

Stock firmware stores only the first 512 bytes of the rootfs partition
encrypted, with AES-128-CFB1 (key: a `TP_LINK…` string inside vmlinux; IV:
`55 AA DE AD C0 DE "LINUXExT" AA 55`). The partition parser decrypts it once at
boot and keeps the plaintext in a RAM buffer. From
`drivers/mtd/redboot.c` in the GPL release:

```c
#define ENCRYPT_ROOTFS_HEADER_SIZE (512)

int decrypt_rootfs_header_flg = 0;
long long rootfs_start = 0;
unsigned char decrypt_rootfs_header_buffer[ENCRYPT_ROOTFS_HEADER_SIZE] = {0};

static int decrypt_rootfs_header(struct mtd_info *master, int offset)
{
	...
	ret = _AES_cfb1_decrypt_rijndael(AES_CFB1_key, AES_KEY_LEN, AES_CFB1_iv,
	                                 plain, ENCRYPT_ROOTFS_HEADER_SIZE << 3,
	                                 decrypt_rootfs_header_buffer);
	...
}
```

So far so reasonable — SquashFS has to see a valid superblock. The part that
matters is where the substitution happens. It is not in the SquashFS driver, and
not in the rootfs partition's own read path. It is in `part_read()` in
`drivers/mtd/mtdpart.c`, which every MTD partition goes through:

```c
long long start = (long long)from + part->offset;
...
res = part->master->_read(part->master, from + part->offset, len, retlen, buf);
if (decrypt_rootfs_header_flg) {
	end = start + (long long)(*retlen);
	rootfs_end = rootfs_start + ENCRYPT_ROOTFS_HEADER_SIZE;

	if (end <= rootfs_start || start >= rootfs_end) {
		;  /* nothing to do */
	} else {
		common_start = max(start, rootfs_start);
		common_end   = min(end,   rootfs_end);
		memcpy(buf + ..., decrypt_rootfs_header_buffer + ...,
		       common_end - common_start);
	}
}
```

The overlap test is on `from + part->offset` — the **absolute flash address**.
It does not care which partition you opened. Read `0x1b0000` through the
whole-chip node (`ld`, `/dev/mtd13` on this firmware), through `rootfs` itself,
or through any other partition that spans it, and the kernel splices the same
RAM buffer over your data on the way out. `part_read_oob()` has the identical
block.

There is no corresponding hook on `part_write()`. The write goes to the chip
untouched.

## Consequences

- **A read-back verifier can never pass at that offset on stock firmware.** The
  bytes it compares against were substituted after the chip was read.
- Nothing is special about the address itself. The same test at the start of
  another mounted SquashFS, or inside a mounted JFFS2 partition, verifies
  normally — it is this one 512-byte window, and only while the stock kernel is
  the one doing the reading.
- A full-chip dump taken from stock is therefore *not* a faithful image: bytes
  `0x1b0000`–`0x1b01ff` are plaintext where the chip holds ciphertext. If you
  ever restore such a dump, expect the stock kernel to fail to mount its rootfs
  — it would be handed plaintext where it decrypts. Keep the encrypted original,
  or re-encrypt that window before writing it back. (Not tested: nothing here
  needed a restore to stock.)
- Once thingino is running, its kernel has no such hook, and the same offset
  reads back whatever is actually there. That is the cheap way to confirm your
  write landed: verify from the new system, not the old one.

## Working with it

`mtdwrite` in this repository takes `--noverify=OFF:LEN` and excludes that
window — and only that window — from the comparison, in both the inline check
and the final re-verify pass:

```sh
mtdwrite --noverify=0x1b0000:0x200 ... image.bin /dev/mtd13
```

Everything else is still erased, written, read back, retried on mismatch, and
re-verified across the whole range afterwards.

Treating the mismatch as real is the dangerous reading of it. A verifier that
aborts at `0x1b0000` has, by then, already overwritten the kernel at
`0x70200`–`0x1affff`, and if the boot sector was left for last the camera is
behind a stock U-Boot with no network, no `fatload`, no boot delay and no button
handling. Writing the boot sector first costs nothing and turns that into a
recoverable state.
