# The progress bar of "send" and "receive"

import shutil

BAR_WIDTH = 100  # Shorter if the terminal is narrower


def show_progress(label: str, done: int, total: int | None, amounts: str):
    """Redraw the progress line. A total of None means that it is unknown.

    The line must not be wider than the terminal: "\r" can't go back up over a line that has wrapped.
    """

    width = shutil.get_terminal_size().columns - 1  # Writing in the last column can wrap too

    if total is None:
        line = f"{label} {amounts}"
    else:
        percent = min(done * 100 // total, 100) if total > 0 else 100
        tail = f"{percent}% {amounts}"
        bar_width = min(BAR_WIDTH, width - len(label) - len(tail) - 2)

        if bar_width >= 10:
            filled = bar_width * percent // 100
            line = f"{label} {'▬' * filled}{' ' * (bar_width - filled)} {tail}"
        else:  # No room for a bar
            line = tail

    print(f"\r{line[:width].ljust(width)}", end="", flush=True)  # The spaces erase the previous line
