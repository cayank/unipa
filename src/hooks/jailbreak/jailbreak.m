#import <Foundation/Foundation.h>
#import <objc/runtime.h>
#import <errno.h>
#import <fcntl.h>
#import <stdarg.h>
#import <stdio.h>
#import <string.h>
#import <sys/mount.h>
#import <sys/stat.h>
#import <sys/sysctl.h>
#import <mach-o/dyld.h>
#import "pinning/fishhook.h"

#ifndef PT_DENY_ATTACH
#define PT_DENY_ATTACH 31
#endif

static char appBundleName[256];

static BOOL looksLikeJailbreak(const char *path) {
    if (!path) return NO;
    static const char *const needles[] = {
        "/bin/bash", "/bin/sh", "/bin/su", "/bin/zsh", "/etc/apt", "/private/etc/apt",
        "cydia", "Cydia", "substrate", "Substrate", "frida", "/jb/", "/jb ", "jailbreak",
        "sileo", "Sileo", "electra", "undecimus", "dpkg", "/usr/sbin/sshd", "/usr/bin/ssh",
        "/usr/libexec/ssh-keysign", "/usr/libexec/sftp-server", "ssh/sshd_config", "/var/lib/apt",
        "/var/lib/cydia", "/var/cache/apt", "/var/stash", "/.cydia_no_stash", "libjailbreak",
        "MobileSubstrate", "TweakInject", "/var/jb", "/private/var/jb",
        "checkra1n.app", "blackra1n.app", "FakeCarrier.app", "Icy.app", "IntelliScreen.app",
        "MxTube.app", "RockApp.app", "SBSettings.app", "WinterBoard.app", "Palera1n.app",
        "Zebra.app", "TrollStore.app", NULL,
    };
    for (int i = 0; needles[i]; i++) {
        if (strstr(path, needles[i])) return YES;
    }
    return NO;
}

static BOOL looksLikeInjectedLibrary(const char *path) {
    if (!path) return NO;
    const char *name = strrchr(path, '/');
    name = name ? name + 1 : path;
    if (strncmp(name, "lib", 3) != 0 || strlen(name) != 21 || strcmp(name + 15, ".dylib") != 0) return NO;
    for (const char *p = name + 3; p < name + 15; p++) {
        if (!(('0' <= *p && *p <= '9') || ('a' <= *p && *p <= 'f'))) return NO;
    }
    return YES;
}

static BOOL hiddenScheme(NSURL *url) {
    NSString *scheme = url.scheme.lowercaseString;
    return [scheme isEqualToString:@"cydia"] || [scheme isEqualToString:@"sileo"] ||
           [scheme isEqualToString:@"zbra"] || [scheme isEqualToString:@"filza"] ||
           [scheme isEqualToString:@"undecimus"] || [scheme isEqualToString:@"activator"];
}

static int (*originalStat)(const char *, struct stat *);
static int (*originalLstat)(const char *, struct stat *);
static int (*originalAccess)(const char *, int);
static FILE *(*originalFopen)(const char *, const char *);
static int (*originalOpen)(const char *, int, ...);
static int (*originalStatfs)(const char *, struct statfs *);
static const char *(*originalDyldGetImageName)(uint32_t);
static int (*originalPtrace)(int, pid_t, caddr_t, int);
static int (*originalSysctl)(int *, u_int, void *, size_t *, void *, size_t);

static int hiddenStat(const char *path, struct stat *result) {
    if (looksLikeJailbreak(path)) { errno = ENOENT; return -1; }
    return originalStat ? originalStat(path, result) : -1;
}

static int hiddenLstat(const char *path, struct stat *result) {
    if (looksLikeJailbreak(path)) { errno = ENOENT; return -1; }
    return originalLstat ? originalLstat(path, result) : -1;
}

static int hiddenAccess(const char *path, int mode) {
    if (looksLikeJailbreak(path)) { errno = ENOENT; return -1; }
    return originalAccess ? originalAccess(path, mode) : -1;
}

static FILE *hiddenFopen(const char *path, const char *mode) {
    if (looksLikeJailbreak(path)) { errno = ENOENT; return NULL; }
    return originalFopen ? originalFopen(path, mode) : NULL;
}

static int hiddenOpen(const char *path, int flags, ...) {
    if (looksLikeJailbreak(path)) { errno = ENOENT; return -1; }
    if (!(flags & O_CREAT)) return originalOpen ? originalOpen(path, flags) : -1;
    va_list arguments;
    va_start(arguments, flags);
    mode_t mode = (mode_t)va_arg(arguments, int);
    va_end(arguments);
    return originalOpen ? originalOpen(path, flags, mode) : -1;
}

static int hiddenStatfs(const char *path, struct statfs *buffer) {
    int result = originalStatfs ? originalStatfs(path, buffer) : -1;
    if (result == 0 && path && appBundleName[0] && strstr(path, appBundleName)) buffer->f_flags |= MNT_RDONLY;
    return result;
}

static const char *hiddenImageName(uint32_t index) {
    const char *name = originalDyldGetImageName ? originalDyldGetImageName(index) : NULL;
    if (looksLikeJailbreak(name) || looksLikeInjectedLibrary(name)) return "/usr/lib/libSystem.B.dylib";
    return name;
}

static int hiddenPtrace(int request, pid_t pid, caddr_t address, int data) {
    if (request == PT_DENY_ATTACH) return 0;
    return originalPtrace ? originalPtrace(request, pid, address, data) : 0;
}

static int hiddenSysctl(int *name, u_int nameCount, void *oldValue, size_t *oldLength, void *newValue, size_t newLength) {
    int result = originalSysctl ? originalSysctl(name, nameCount, oldValue, oldLength, newValue, newLength) : -1;
    if (result == 0 && name && oldValue && oldLength && nameCount >= 4 &&
        name[0] == CTL_KERN && name[1] == KERN_PROC && name[2] == KERN_PROC_PID &&
        *oldLength >= sizeof(struct kinfo_proc)) {
        struct kinfo_proc *process = oldValue;
        process->kp_proc.p_flag &= ~P_TRACED;
    }
    return result;
}

static BOOL (*originalFileExists)(id, SEL, NSString *);
static BOOL fileExists(id self, SEL selector, NSString *path) {
    if (looksLikeJailbreak(path.fileSystemRepresentation)) return NO;
    return originalFileExists ? originalFileExists(self, selector, path) : NO;
}

static BOOL (*originalFileExistsIsDir)(id, SEL, NSString *, BOOL *);
static BOOL fileExistsIsDir(id self, SEL selector, NSString *path, BOOL *isDirectory) {
    if (looksLikeJailbreak(path.fileSystemRepresentation)) {
        if (isDirectory) *isDirectory = NO;
        return NO;
    }
    return originalFileExistsIsDir ? originalFileExistsIsDir(self, selector, path, isDirectory) : NO;
}

static BOOL (*originalCanOpenURL)(id, SEL, NSURL *);
static BOOL canOpenURL(id self, SEL selector, NSURL *url) {
    if (hiddenScheme(url)) return NO;
    return originalCanOpenURL ? originalCanOpenURL(self, selector, url) : NO;
}

static void swizzle(Class cls, SEL selector, IMP replacement, IMP *original) {
    if (!cls) return;
    Method method = class_getInstanceMethod(cls, selector);
    if (method) *original = method_setImplementation(method, replacement);
}

__attribute__((constructor)) static void installJailbreakBypass(void) {
    @autoreleasepool {
        const char *name = NSBundle.mainBundle.bundlePath.lastPathComponent.fileSystemRepresentation;
        if (name) strlcpy(appBundleName, name, sizeof appBundleName);

        struct rebinding hooks[] = {
            {"stat", (void *)hiddenStat, (void **)&originalStat},
            {"lstat", (void *)hiddenLstat, (void **)&originalLstat},
            {"access", (void *)hiddenAccess, (void **)&originalAccess},
            {"fopen", (void *)hiddenFopen, (void **)&originalFopen},
            {"open", (void *)hiddenOpen, (void **)&originalOpen},
            {"statfs", (void *)hiddenStatfs, (void **)&originalStatfs},
            {"_dyld_get_image_name", (void *)hiddenImageName, (void **)&originalDyldGetImageName},
            {"ptrace", (void *)hiddenPtrace, (void **)&originalPtrace},
            {"sysctl", (void *)hiddenSysctl, (void **)&originalSysctl},
        };
        rebind_symbols(hooks, sizeof(hooks) / sizeof(hooks[0]));

        swizzle(NSFileManager.class, @selector(fileExistsAtPath:), (IMP)fileExists, (IMP *)&originalFileExists);
        swizzle(NSFileManager.class, @selector(fileExistsAtPath:isDirectory:), (IMP)fileExistsIsDir, (IMP *)&originalFileExistsIsDir);
        swizzle(NSClassFromString(@"UIApplication"), NSSelectorFromString(@"canOpenURL:"), (IMP)canOpenURL, (IMP *)&originalCanOpenURL);
    }
}
