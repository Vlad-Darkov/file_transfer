# The progress bar of "send" and "receive"

import shutil

BAR_WIDTH = 100  # Shorter if the terminal is narrower

_line_open = False  # Whether the progress line is the last thing printed


def show_progress(label: str, done: int, total: int | None, amounts: str, name: str = ""):
    """Redraw the progress line. A total of None means that it is unknown.

    A name that is too long for the line loses its beginning, so that the file name stays visible.

    The line must not be wider than the terminal: "\r" can't go back up over a line that has wrapped.
    """

    global _line_open
    _line_open = True

    width = shutil.get_terminal_size().columns - 1  # Writing in the last column can wrap too

    percent = None

    if total is not None:
        percent = min(done * 100 // total, 100) if total > 0 else 100

    tail = amounts if percent is None else f"{percent}% {amounts}"

    if name:
        room = max(width - len(label) - len(tail) - 13, 20)  # 13: spaces and the shortest bar
        label = f"{label} {name if len(name) <= room else '...' + name[3 - room:]}"

    if percent is None:
        line = f"{label} {amounts}"
    else:
        bar_width = min(BAR_WIDTH, width - len(label) - len(tail) - 2)

        if bar_width >= 10:
            filled = bar_width * percent // 100
            line = f"{label} {'▬' * filled}{' ' * (bar_width - filled)} {tail}"
        else:  # No room for a bar. With a name, the end of the line is cut off instead of the name
            line = f"{label} {tail}" if name else tail

    print(f"\r{line[:width].ljust(width)}", end="", flush=True)  # The spaces erase the previous line


def end_progress():
    """Keep the progress line and go to the next one, if there is one. Call this before printing anything else."""

    global _line_open

    if _line_open:
        print()
        _line_open = False
