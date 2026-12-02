// A LaunchServices application owns the removable-volume permission for this root.
ObjC.import('Foundation');
ObjC.bindFunction('open', ['int', ['string', 'int']]);
ObjC.bindFunction('mkdir', ['int', ['string', 'unsigned short']]);
ObjC.bindFunction('rmdir', ['int', ['string']]);
ObjC.bindFunction('__error', ['int *', []]);
ObjC.bindFunction('strerror', ['string', ['int']]);

function run() {
    const bundle = $.NSBundle.mainBundle;
    function setting(name) {
        return ObjC.unwrap(bundle.objectForInfoDictionaryKey(name));
    }
    const root = setting('SAUInstallRoot');
    const local = setting('SAULauncherDirectory');
    const args = ObjC.deepUnwrap($.NSProcessInfo.processInfo.arguments);
    const index = args.indexOf('--sau-volume-login');
    const generation = index < 0 ? null : args[index + 1];
    function current() {
        const plist = $.NSDictionary.dictionaryWithContentsOfFile(setting('SAULoginPlist'));
        const spec = ObjC.deepUnwrap(plist);
        return generation && spec && spec.EnvironmentVariables &&
            spec.EnvironmentVariables.SAU_VOLUME_LOGIN_GENERATION === generation;
    }
    function report(message) {
        if (!current()) return;
        if (!$(message).writeToFileAtomicallyEncodingError(local + '/result', true, $.NSUTF8StringEncoding, null)) {
            throw new Error('Cannot save launcher status');
        }
    }
    function reportFileError(code, operation, path) {
        const reason = code === 1 ? 'denied' : code === 13 ? 'permissions' : 'unavailable';
        report(reason + ': ' + operation + ' ' + path + ' (errno ' + code + ': ' + $.strerror(code) + ')');
    }

    try {
        if (!current()) return;
        report('checking: waiting for access to the worker installation');
        const identityPath = root + '/state/machine-id';
        const fd = $.open(identityPath, 0); // O_RDONLY
        if (fd < 0) {
            reportFileError($.__error()[0], 'open', identityPath);
            return;
        }
        const file = $.NSFileHandle.alloc.initWithFileDescriptorCloseOnDealloc(fd, true);
        const identity = ObjC.unwrap($.NSString.alloc.initWithDataEncoding(file.readDataOfLength(64), $.NSUTF8StringEncoding));
        file.closeFile;
        if (!identity || identity.trim() !== setting('SAUMachineID')) {
            report('unavailable: the mounted volume contains a different worker installation');
            return;
        }
        const probe = root + '/state/.volume-access-' + ObjC.unwrap($.NSUUID.UUID.UUIDString);
        if ($.mkdir(probe, 448) !== 0) { // 0700
            reportFileError($.__error()[0], 'mkdir', probe);
            return;
        }
        if ($.rmdir(probe) !== 0) {
            reportFileError($.__error()[0], 'rmdir', probe);
            return;
        }

        if (!current()) return;
        const log = $.NSFileHandle.fileHandleForWritingAtPath(local + '/launcher.log');
        log.seekToEndOfFile;
        const host = $.NSTask.alloc.init;
        host.executableURL = $.NSURL.fileURLWithPath(root + '/release-host.sh');
        host.currentDirectoryURL = $.NSURL.fileURLWithPath(root);
        const environment = $.NSProcessInfo.processInfo.environment.mutableCopy;
        environment.setObjectForKey($(generation), $('SAU_VOLUME_LOGIN_GENERATION'));
        host.environment = environment;
        host.standardOutput = log;
        host.standardError = log;
        report('starting: launching the worker release host');
        if (!host.launchAndReturnError(null)) {
            report('failed: could not start ' + root + '/release-host.sh');
            return;
        }
        while (host.running) {
            $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.5));
        }
        report(host.terminationStatus === 0 ? 'stopped' : 'failed: release host exit ' + host.terminationStatus);
    } catch (error) {
        report('failed: ' + String(error));
    }
}
