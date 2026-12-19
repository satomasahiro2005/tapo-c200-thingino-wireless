/* cfwsh: minimal shell server for the Tapo C200 V5 (MIPS32r2 LE).
 *
 * An entry point for the owner to get a shell on their own camera. Connecting
 * to the listening port opens /bin/sh. The stock busybox has neither telnetd
 * nor nc, so this is provided separately.
 *
 * Build:
 *   mipsel-linux-gnu-gcc -static -Os -s -o cfwsh cfwsh.c
 */
#include <arpa/inet.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

int main(int argc, char **argv)
{
	int port = (argc > 1) ? atoi(argv[1]) : 2323;
	int srv, one = 1;
	struct sockaddr_in addr;

	signal(SIGCHLD, SIG_IGN);
	signal(SIGPIPE, SIG_IGN);

	srv = socket(AF_INET, SOCK_STREAM, 0);
	if (srv < 0)
		return 1;
	setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);

	memset(&addr, 0, sizeof addr);
	addr.sin_family = AF_INET;
	addr.sin_addr.s_addr = htonl(INADDR_ANY);
	addr.sin_port = htons((unsigned short)port);
	if (bind(srv, (struct sockaddr *)&addr, sizeof addr) < 0)
		return 2;
	if (listen(srv, 4) < 0)
		return 3;

	/* The parent exits; the child detaches and stays resident */
	if (fork() != 0)
		return 0;
	setsid();

	for (;;) {
		int fd = accept(srv, NULL, NULL);
		if (fd < 0)
			continue;
		if (fork() == 0) {
			close(srv);
			dup2(fd, 0);
			dup2(fd, 1);
			dup2(fd, 2);
			if (fd > 2)
				close(fd);
			execl("/bin/sh", "sh", "-i", (char *)NULL);
			_exit(127);
		}
		close(fd);
	}
}
