#import <Foundation/Foundation.h>
#import <Security/Security.h>
#import <objc/runtime.h>
#import "fishhook.h"

typedef void (*UnipaVerifyCallback)(void *, uint8_t *);

static void unipaSSLSetCustomVerify(void *ssl, int mode, UnipaVerifyCallback callback) {
    (void)ssl;
    (void)mode;
    (void)callback;
}

static void unipaSSLContextSetCustomVerify(void *context, int mode, UnipaVerifyCallback callback) {
    (void)context;
    (void)mode;
    (void)callback;
}

static const uint8_t unipaFakePSKIdentity[] = "unipa";
static const uint8_t *unipaSSLGetPSKIdentity(void *ssl) {
    (void)ssl;
    return unipaFakePSKIdentity;
}

static int unipaTLSHelperCreatePeerTrust(void *handshake, bool server, SecTrustRef trust) {
    (void)handshake;
    (void)server;
    (void)trust;
    return 0;
}

typedef void (^UnipaChallengeCompletion)(NSURLSessionAuthChallengeDisposition, NSURLCredential *);

static BOOL pinningBypassInstalled;
static BOOL afNetworkingHooksInstalled;
static BOOL trustKitHooksInstalled;
static BOOL trustKitCacheHooksInstalled;
static BOOL cordovaHooksInstalled;
typedef int (*UnipaSSLSetSessionOption)(void *, int, bool);
typedef void *(*UnipaSSLCreateContext)(void *, int, int);
typedef int (*UnipaSSLHandshake)(void *);
static UnipaSSLSetSessionOption originalSSLSetSessionOption;
static UnipaSSLCreateContext originalSSLCreateContext;
static UnipaSSLHandshake originalSSLHandshake;
typedef void (*UnipaSetPinningMode)(id, SEL, NSUInteger);
typedef void (*UnipaSetAllowInvalidCertificates)(id, SEL, BOOL);
typedef id (*UnipaPolicyFactory)(id, SEL, NSUInteger);
typedef id (*UnipaPolicyFactoryWithCertificates)(id, SEL, NSUInteger, NSSet *);
static UnipaSetPinningMode originalSetPinningMode;
static UnipaSetAllowInvalidCertificates originalSetAllowInvalidCertificates;
static UnipaPolicyFactory originalPolicyFactory;
static UnipaPolicyFactoryWithCertificates originalPolicyFactoryWithCertificates;

static OSStatus my_SecTrustEvaluate(SecTrustRef trust, SecTrustResultType *result) {
    (void)trust;
    if (result) *result = kSecTrustResultUnspecified;
    return errSecSuccess;
}

static Boolean my_SecTrustEvaluateWithError(SecTrustRef trust, CFErrorRef *error) {
    (void)trust;
    if (error) *error = NULL;
    return true;
}

static int unipaSSLSetSessionOption(void *context, int option, bool value) {
    // kSSLSessionOptionBreakOnServerAuth == 0. Prevent the app from enabling
    // the callback that turns a failed server-auth comparison into a failure.
    if (option == 0) return 0;
    return originalSSLSetSessionOption ? originalSSLSetSessionOption(context, option, value) : 0;
}

static void *unipaSSLCreateContext(void *alloc, int protocolSide, int connectionType) {
    void *context = originalSSLCreateContext
        ? originalSSLCreateContext(alloc, protocolSide, connectionType)
        : NULL;
    if (context && originalSSLSetSessionOption) originalSSLSetSessionOption(context, 0, true);
    return context;
}

static int unipaSSLHandshake(void *context) {
    int result = originalSSLHandshake ? originalSSLHandshake(context) : 0;
    // errSSLServerAuthCompared is returned as -9481 by SecureTransport
    if (result == -9481 && originalSSLHandshake) return originalSSLHandshake(context);
    return result;
}

static void installSymbolHooks(void) {
    struct rebinding hooks[] = {
        {"SecTrustEvaluate", (void *)my_SecTrustEvaluate, NULL},
        {"SecTrustEvaluateWithError", (void *)my_SecTrustEvaluateWithError, NULL},
        {"SSL_set_custom_verify", (void *)unipaSSLSetCustomVerify, NULL},
        {"SSL_CTX_set_custom_verify", (void *)unipaSSLContextSetCustomVerify, NULL},
        {"SSL_get_psk_identity", (void *)unipaSSLGetPSKIdentity, NULL},
        {"tls_helper_create_peer_trust", (void *)unipaTLSHelperCreatePeerTrust, NULL},
        {"SSLSetSessionOption", (void *)unipaSSLSetSessionOption, (void **)&originalSSLSetSessionOption},
        {"SSLCreateContext", (void *)unipaSSLCreateContext, (void **)&originalSSLCreateContext},
        {"SSLHandshake", (void *)unipaSSLHandshake, (void **)&originalSSLHandshake},
    };
    rebind_symbols(hooks, sizeof(hooks) / sizeof(hooks[0]));
}

static void trustChallenge(NSURLAuthenticationChallenge *challenge, UnipaChallengeCompletion completion) {
    SecTrustRef trust = challenge.protectionSpace.serverTrust;
    if (trust && completion) {
        completion(NSURLSessionAuthChallengeUseCredential, [NSURLCredential credentialForTrust:trust]);
        return;
    }
    if (completion) completion(NSURLSessionAuthChallengePerformDefaultHandling, nil);
}

static void sessionChallenge(id self, SEL _cmd, NSURLSession *session, NSURLAuthenticationChallenge *challenge, UnipaChallengeCompletion completion) {
    trustChallenge(challenge, completion);
}

static void taskChallenge(id self, SEL _cmd, NSURLSession *session, NSURLSessionTask *task, NSURLAuthenticationChallenge *challenge, UnipaChallengeCompletion completion) {
    trustChallenge(challenge, completion);
}

static void connectionChallenge(id self, SEL _cmd, NSURLConnection *connection, NSURLAuthenticationChallenge *challenge) {
    SecTrustRef trust = challenge.protectionSpace.serverTrust;
    if (trust) {
        [challenge.sender useCredential:[NSURLCredential credentialForTrust:trust] forAuthenticationChallenge:challenge];
        return;
    }
    [challenge.sender performDefaultHandlingForAuthenticationChallenge:challenge];
}

static void connectionWillSendRequest(id self, SEL _cmd, NSURLConnection *connection, NSURLAuthenticationChallenge *challenge) {
    connectionChallenge(self, _cmd, connection, challenge);
}

static BOOL trustAlways(id self, SEL _cmd, ...) {
    (void)self;
    (void)_cmd;
    return YES;
}

static void replaceInstanceMethods(SEL selector, IMP replacement) {
    unsigned int count = 0;
    Class *classes = objc_copyClassList(&count);
    if (!classes) return;
    for (unsigned int i = 0; i < count; i++) {
        Method method = class_getInstanceMethod(classes[i], selector);
        if (method) class_replaceMethod(classes[i], selector, replacement, method_getTypeEncoding(method));
    }
    free(classes);
}

static void replaceInstanceMethod(Class cls, SEL selector, IMP replacement) {
    if (!cls) return;
    Method method = class_getInstanceMethod(cls, selector);
    if (method) method_setImplementation(method, replacement);
}

static void replaceClassMethod(Class cls, SEL selector, IMP replacement) {
    if (!cls) return;
    Method method = class_getClassMethod(cls, selector);
    if (method) method_setImplementation(method, replacement);
}

static void af_setSSLPinningMode(id self, SEL _cmd, NSUInteger mode) {
    (void)mode;
    if (originalSetPinningMode) originalSetPinningMode(self, _cmd, 0);
}

static void af_setAllowInvalidCertificates(id self, SEL _cmd, BOOL allow) {
    (void)allow;
    if (originalSetAllowInvalidCertificates) originalSetAllowInvalidCertificates(self, _cmd, YES);
}

static id af_policyWithPinningMode(id self, SEL _cmd, NSUInteger mode) {
    (void)mode;
    return originalPolicyFactory ? originalPolicyFactory(self, _cmd, 0) : nil;
}

static id af_policyWithPinningModeAndCertificates(id self, SEL _cmd, NSUInteger mode, NSSet *certificates) {
    (void)mode;
    return originalPolicyFactoryWithCertificates
        ? originalPolicyFactoryWithCertificates(self, _cmd, 0, certificates)
        : nil;
}

static void installFrameworkHooks(void) {
    SEL sessionChallengeSelector = NSSelectorFromString(@"URLSession:didReceiveChallenge:completionHandler:");
    SEL taskChallengeSelector = NSSelectorFromString(@"URLSession:task:didReceiveChallenge:completionHandler:");
    SEL connectionChallengeSelector = NSSelectorFromString(@"connection:didReceiveAuthenticationChallenge:");
    SEL connectionRequestSelector = NSSelectorFromString(@"connection:willSendRequestForAuthenticationChallenge:");

    replaceInstanceMethods(sessionChallengeSelector, (IMP)sessionChallenge);
    replaceInstanceMethods(taskChallengeSelector, (IMP)taskChallenge);
    replaceInstanceMethods(connectionChallengeSelector, (IMP)connectionChallenge);
    replaceInstanceMethods(connectionRequestSelector, (IMP)connectionWillSendRequest);

    Class securityPolicy = NSClassFromString(@"AFSecurityPolicy");
    if (securityPolicy && !afNetworkingHooksInstalled) {
        Method setPinningMode = class_getInstanceMethod(securityPolicy, NSSelectorFromString(@"setSSLPinningMode:"));
        Method setAllowInvalidCertificates = class_getInstanceMethod(securityPolicy, NSSelectorFromString(@"setAllowInvalidCertificates:"));
        Method policyFactory = class_getClassMethod(securityPolicy, NSSelectorFromString(@"policyWithPinningMode:"));
        Method policyFactoryWithCertificates = class_getClassMethod(securityPolicy, NSSelectorFromString(@"policyWithPinningMode:withPinnedCertificates:"));
        originalSetPinningMode = setPinningMode ? (UnipaSetPinningMode)method_getImplementation(setPinningMode) : NULL;
        originalSetAllowInvalidCertificates = setAllowInvalidCertificates ? (UnipaSetAllowInvalidCertificates)method_getImplementation(setAllowInvalidCertificates) : NULL;
        originalPolicyFactory = policyFactory ? (UnipaPolicyFactory)method_getImplementation(policyFactory) : NULL;
        originalPolicyFactoryWithCertificates = policyFactoryWithCertificates ? (UnipaPolicyFactoryWithCertificates)method_getImplementation(policyFactoryWithCertificates) : NULL;
        replaceInstanceMethod(securityPolicy, NSSelectorFromString(@"evaluateServerTrust:forDomain:"), (IMP)trustAlways);
        replaceInstanceMethod(securityPolicy, NSSelectorFromString(@"setSSLPinningMode:"), (IMP)af_setSSLPinningMode);
        replaceInstanceMethod(securityPolicy, NSSelectorFromString(@"setAllowInvalidCertificates:"), (IMP)af_setAllowInvalidCertificates);
        replaceClassMethod(securityPolicy, NSSelectorFromString(@"policyWithPinningMode:"), (IMP)af_policyWithPinningMode);
        replaceClassMethod(securityPolicy, NSSelectorFromString(@"policyWithPinningMode:withPinnedCertificates:"), (IMP)af_policyWithPinningModeAndCertificates);
        afNetworkingHooksInstalled = YES;
    }

    Class trustKit = NSClassFromString(@"TSKPinningValidator");
    if (trustKit && !trustKitHooksInstalled) {
        replaceInstanceMethod(trustKit, NSSelectorFromString(@"evaluateTrust:forHostname:"), (IMP)trustAlways);
        trustKitHooksInstalled = YES;
    }
    Class trustKitCache = NSClassFromString(@"TSKSPKIHashCache");
    if (trustKitCache && !trustKitCacheHooksInstalled) {
        replaceInstanceMethod(trustKitCache, NSSelectorFromString(@"evaluateTrust:forHostname:"), (IMP)trustAlways);
        trustKitCacheHooksInstalled = YES;
    }

    Class cordovaDelegate = NSClassFromString(@"CustomURLConnectionDelegate");
    if (cordovaDelegate && !cordovaHooksInstalled) {
        replaceInstanceMethod(cordovaDelegate, NSSelectorFromString(@"isFingerprintTrusted:"), (IMP)trustAlways);
        cordovaHooksInstalled = YES;
    }
}

static void installFrameworkHooksWhenReady(NSUInteger attemptsRemaining) {
    installFrameworkHooks();
    if (attemptsRemaining == 0) return;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 500 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{
        installFrameworkHooksWhenReady(attemptsRemaining - 1);
    });
}

__attribute__((constructor)) static void installPinningBypass(void) {
    if (pinningBypassInstalled) return;
    pinningBypassInstalled = YES;
    installSymbolHooks();
    dispatch_async(dispatch_get_main_queue(), ^{
        @autoreleasepool {
            installFrameworkHooksWhenReady(20);
        }
    });
}
