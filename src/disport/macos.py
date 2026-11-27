"""Launch a signed host through Launch Services, without Terminal TCC grants."""
from pathlib import Path
import plistlib

import psutil

from .backend import Failure


class ApplicationProcess:
    def __init__(self, pid):
        self.pid = pid
        self.process = psutil.Process(pid)

    def poll(self):
        try:
            return None if self.process.is_running() and self.process.status() != psutil.STATUS_ZOMBIE else 0
        except psutil.NoSuchProcess:
            return 0

    def wait(self):
        try:
            return self.process.wait()
        except psutil.NoSuchProcess:
            return 0


def launch_host(binary, config, environment):
    binary = Path(binary).resolve()
    bundle = binary.parents[2]
    try:
        info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
        if (bundle.suffix != ".app" or info.get("CFBundleExecutable") != binary.name or
                binary != bundle / "Contents/MacOS" / binary.name):
            raise ValueError("Invalid bundle")
    except (OSError, ValueError, plistlib.InvalidFileException):
        raise Failure("invalid-runtime", "署名済み共有ホストのアプリ構成を確認してください") from None
    try:
        from AppKit import (NSWorkspace, NSWorkspaceLaunchNewInstance,
                            NSWorkspaceLaunchWithoutActivation,
                            NSWorkspaceLaunchConfigurationArguments,
                            NSWorkspaceLaunchConfigurationEnvironment)
        from Foundation import NSURL
    except ImportError:
        raise Failure("macos-launch-unavailable", "Mac用のPyObjC依存を同期してください") from None
    # This synchronous API is retained for the Big Sur target. Launch Services
    # returns the actual PID; no process-name search or borrowed running app.
    app, error = NSWorkspace.sharedWorkspace().launchApplicationAtURL_options_configuration_error_(
        NSURL.fileURLWithPath_(str(bundle)),
        NSWorkspaceLaunchNewInstance | NSWorkspaceLaunchWithoutActivation,
        {NSWorkspaceLaunchConfigurationArguments: [str(config)],
         NSWorkspaceLaunchConfigurationEnvironment: environment}, None)
    if app is None or error is not None:
        raise Failure("macos-launch-failed", "macOSが共有ホストを起動できませんでした。署名とOSの確認画面を確認してください")
    process = ApplicationProcess(int(app.processIdentifier()))
    if (Path(process.process.exe()).resolve() != binary or
            str(config) not in process.process.cmdline()):
        # A mismatch must never grant ownership or stop an unrelated process.
        raise Failure("ownership-unverified", "起動した共有ホストの実体と引数を確認できません")
    return process
