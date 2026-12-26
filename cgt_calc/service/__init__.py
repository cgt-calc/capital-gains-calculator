"""The desktop app's way into `cgt_calc.core`: a program beside its window.

`python -m cgt_calc.service LIST_FOLDER LOOKUPS_FOLDER` reads one JSON request a
line and writes one JSON answer a line. Only the app that ships with it reads
them, so their format can change in any release. Other programs call
`cgt_calc.core`.
"""
