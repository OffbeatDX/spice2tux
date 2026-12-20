"""Optional KDialog/Zenity setup menu (only invoked on explicit `--setup`)."""
import os
import shutil
import subprocess as sp
import tempfile


def _pick_buffer(kde: bool, title: str, pref) -> None:
    prompt = f"{pref.label} buffer for this game\nLarger buffers help if audio crackles."
    if pref.label == "PipeWire":
        prompt += "\nPipeWire may negotiate a different graph quantum."
    if pref.override:
        prompt += f"\nCommand line overrides this launch with {pref.override} frames."
    current = pref.saved
    sizes = pref.sizes
    if kde:
        cmd = ["kdialog", "--title", title, "--geometry", "500x340", "--radiolist", prompt]
    else:
        cmd = [
            "zenity", "--title", title, "--list", "--text", prompt,
            "--column", "ID", "--column", "Buffer size", "--hide-column", "1",
            "--print-column", "1", "--width", "460", "--height", "480",
        ]
        sizes = tuple(sorted(sizes, key=lambda s: s != current))
    for size in sizes:
        label = f"{size} frames" + (" (default)" if size == pref.default else "")
        if kde:
            cmd.extend([size, label, "on" if size == current else "off"])
        else:
            cmd.extend([size, f"Keep {label}" if size == current else label])
    res = sp.run(cmd, stdout=sp.PIPE, text=True)
    choice = res.stdout.strip()
    if res.returncode == 0 and choice in pref.sizes:
        pref.save(choice)


def show_menu(game_name: str, report: str, ok: bool, buffers: dict) -> str | None:
    gui = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    kde = bool(gui and shutil.which("kdialog"))
    zenity = bool(gui and shutil.which("zenity"))
    if not kde and not zenity:
        print(report)
        print("\nInstall KDialog or Zenity for the interactive menu, or launch via CLI.")
        return None

    title = f"Spice2x Linux  ·  {game_name}"
    while True:
        choices = [("play", "Start game"), ("config", "Configure controls and options (-cfg)")]
        for key, pref in buffers.items():
            saved = pref.saved
            suffix = " (default)" if saved == pref.default else ""
            choices.append((key, f"{pref.label} buffer  ·  {saved} frames{suffix}"))
        choices.append(("check", "Check setup and show paths"))
        if kde:
            cmd = ["kdialog", "--title", title, "--geometry", "500x280", "--menu", "Choose an action"]
        else:
            cmd = [
                "zenity", "--title", title, "--list", "--text", "Choose an action",
                "--column", "ID", "--column", "Action", "--hide-column", "1",
                "--print-column", "1", "--width", "460", "--height", "380",
            ]
        if ok:
            res = sp.run(cmd + [s for row in choices for s in row], stdout=sp.PIPE, text=True)
            if res.returncode != 0:
                return None
            action = res.stdout.strip()
            if action in buffers:
                _pick_buffer(kde, title, buffers[action])
                continue
            if action != "check":
                return action
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as tmp:
            tmp.write(report)
            tmp.flush()
            if kde:
                sp.run(["kdialog", "--title", title, "--textbox", tmp.name, "780", "520"])
            else:
                sp.run(["zenity", "--title", title, "--text-info", "--filename", tmp.name,
                        "--width", "780", "--height", "520"])
        if not ok:
            return None
