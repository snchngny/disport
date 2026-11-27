"""Display metadata only; no pixels are captured or OS modes changed."""
from .backend import Failure


def enumerate_displays(platform):
    if platform == "win32":
        import win32api
        import win32con
        result = []
        for handle, _, _ in win32api.EnumDisplayMonitors():
            info = win32api.GetMonitorInfo(handle)
            mode = win32api.EnumDisplaySettings(info["Device"], win32con.ENUM_CURRENT_SETTINGS)
            result.append({"id": "win:" + info["Device"], "name": info["Device"],
                           "width": mode.PelsWidth, "height": mode.PelsHeight,
                           "primary": bool(info["Flags"] & 1)})
        return result
    if platform == "darwin":
        from AppKit import NSScreen
        screens = NSScreen.screens()
        return [{"id": "mac:" + str(int(screen.deviceDescription()["NSScreenNumber"])),
                 "name": str(screen.localizedName()),
                 "width": int(screen.frame().size.width * screen.backingScaleFactor()),
                 "height": int(screen.frame().size.height * screen.backingScaleFactor()),
                 "primary": index == 0} for index, screen in enumerate(screens)]
    raise Failure("unsupported-platform", "画面選択はWindowsとmacOSを対象にしています")
