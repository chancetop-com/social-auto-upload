// The signed app owns this installation’s GUI launch and any removable-volume consent.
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
    const state = root + '/state';
    let writable = false;
    const args = ObjC.deepUnwrap($.NSProcessInfo.processInfo.arguments);
    const index = args.indexOf('--sau-volume-login');
    const manual = index < 0;
    const generation = manual ? null : args[index + 1];
    function current() {
        const plist = $.NSDictionary.dictionaryWithContentsOfFile(setting('SAULoginPlist'));
        const spec = ObjC.deepUnwrap(plist);
        return generation && spec && spec.EnvironmentVariables &&
            spec.EnvironmentVariables.SAU_VOLUME_LOGIN_GENERATION === generation;
    }
    function report(message, operation) {
        if (manual || !current()) return;
        const phase = message.split(':', 1)[0];
        if (writable) {
            $(message).writeToFileAtomicallyEncodingError(state + '/launcher-result', true, $.NSUTF8StringEncoding, null);
        }
        // Only a short status is shared in this GUI session, never a path or credentials.
        if (phase === 'checking' || phase === 'starting') return;
        const status = generation + ':' + phase + (operation ? ':' + operation : '');
        setSessionValue(setting('SAUStatusKey'), status);
    }
    function setSessionValue(key, value) {
        const task = $.NSTask.alloc.init;
        task.executableURL = $.NSURL.fileURLWithPath('/bin/launchctl');
        task.arguments = ['setenv', key, value];
        if (task.launchAndReturnError(null)) task.waitUntilExit;
    }
    function alert(message) {
        const app = Application.currentApplication();
        app.includeStandardAdditions = true;
        app.displayAlert('SAU Worker', {message: message});
    }
    function reportFileError(code, operation, path) {
        const reason = ({1: 'denied', 13: 'permissions', 30: 'read-only'})[code] || 'unavailable';
        const detail = reason + ': ' + operation + ' ' + path + ' (errno ' + code + ': ' + $.strerror(code) + ')';
        report(detail, operation);
        if (reason === 'denied' && (manual || (args.includes('--explain-denial') && current()))) {
            if (!manual) setSessionValue(setting('SAUStatusKey') + '_NOTIFIED', '1');
            alert('macOS denied access to ' + root + '. Allow SAU Worker under System Settings > ' +
                  'Privacy & Security > Files & Folders, then run the installation’s cli-service start.');
        } else if (manual) {
            alert(detail);
        }
    }

    try {
        if (!manual && !current()) return;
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
            report('wrong-installation: the mounted volume contains a different worker installation');
            if (manual) alert('The mounted volume contains a different worker installation.');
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

        writable = true;
        if (manual) {
            alert('Access confirmed. Run cli-service start to start this worker.');
            return;
        }
        if (!current()) return;
        const log = $.NSFileHandle.fileHandleForWritingAtPath(state + '/launcher.log');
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
