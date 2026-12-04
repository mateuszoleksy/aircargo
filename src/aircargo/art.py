"""Splash art. The phone page (web/index.html) carries a copy of the same drawing."""

PLANE = r"""
                          ______
                          \     \
                           \     \
       ___                  \     \
       \  \__________________\     \_________________________
        >  [] [] [] [] [] [] [] [] [] [] [] [] [] [] []   _  `-._
       /__/__________________/     /_____________________|_|____.-'
                            /     /
                           /     /
                          /_____/
""".strip("\n").split("\n")

WIDTH = max(len(line) for line in PLANE)
PLANE = [line.ljust(WIDTH) for line in PLANE]

LOGO = "\n".join([
    "▄▀█ █ █▀█ █▀▀ ▄▀█ █▀█ █▀▀ █▀█",
    "█▀█ █ █▀▄ █▄▄ █▀█ █▀▄ █▄█ █▄█",
])

TAGLINE = "on-flight transfer of your files"
