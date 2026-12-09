#include <fcntl.h>
#include <linux/android/binderfs.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>

int main(int argc, char **argv) {
    static const char *nodes[] = {"binder", "hwbinder", "vndbinder"};
    if (argc == 2 && !strcmp(argv[1], "--self-check")) return 0;
    if (argc != 1 || chdir("/run/huaxia-qidian/binder") != 0) return 1;
    int ctl = open("binder-control", O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    if (ctl < 0) return 1;
    for (size_t i = 0; i < sizeof(nodes) / sizeof(*nodes); ++i) {
        struct stat status;
        if (lstat(nodes[i], &status) != 0) {
            struct binderfs_device device = {0};
            snprintf(device.name, sizeof(device.name), "%s", nodes[i]);
            if (ioctl(ctl, BINDER_CTL_ADD, &device) < 0) return 1;
        }
        if (lstat(nodes[i], &status) != 0 || !S_ISCHR(status.st_mode) || chmod(nodes[i], 0666) != 0) return 1;
    }
    return close(ctl) != 0;
}
