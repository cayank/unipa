#import <Foundation/Foundation.h>
#import <Security/SecTask.h>
#import <objc/runtime.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

static NSURL *(*originalGroupURL)(NSFileManager *, SEL, NSString *);
static NSArray<NSString *> *nativeGroups;
static NSString *containerHome;

static NSURL *localGroupURL(NSString *home, NSString *identifier) {
    if (identifier.length > 255 ||
        [identifier rangeOfString:@"\\Agroup\\.[a-zA-Z0-9-]+(?:\\.[a-zA-Z0-9-]+)*\\z"
                          options:NSRegularExpressionSearch].location == NSNotFound) return nil;

    int flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
    int directory = open(home.fileSystemRepresentation, flags);
    if (directory < 0) return nil;
    NSURL *url = [NSURL fileURLWithPath:home isDirectory:YES];
    for (NSString *part in @[@"Library", @"Application Support", @"UnipaAppGroups", identifier]) {
        const char *name = part.fileSystemRepresentation;
        if (mkdirat(directory, name, 0700) != 0 && errno != EEXIST) {
            close(directory);
            return nil;
        }
        int next = openat(directory, name, flags);
        close(directory);
        if (next < 0) return nil;
        directory = next;
        url = [url URLByAppendingPathComponent:part isDirectory:YES];
    }
    close(directory);
    return url;
}

static NSURL *groupURL(NSFileManager *manager, SEL selector, NSString *identifier) {
    if (![identifier hasPrefix:@"group."] || [nativeGroups containsObject:identifier]) {
        return originalGroupURL(manager, selector, identifier);
    }
    return localGroupURL(containerHome, identifier);
}

__attribute__((constructor)) static void installAppGroups(void) {
    @autoreleasepool {
        NSString *home = NSHomeDirectory();
        if (![home containsString:@"/Library/Containers/"] || ![home.lastPathComponent isEqualToString:@"Data"]) return;
        Method method = class_getInstanceMethod(NSFileManager.class, @selector(containerURLForSecurityApplicationGroupIdentifier:));
        if (!method) return;

        SecTaskRef task = SecTaskCreateFromSelf(NULL);
        if (!task) return;
        CFErrorRef error = NULL;
        id groups = CFBridgingRelease(SecTaskCopyValueForEntitlement(task, CFSTR("com.apple.security.application-groups"), &error));
        CFRelease(task);
        if (error) {
            CFRelease(error);
            return;
        }
        nativeGroups = groups;
        containerHome = home;
        originalGroupURL = (typeof(originalGroupURL))method_getImplementation(method);
        method_setImplementation(method, (IMP)groupURL);
    }
}
