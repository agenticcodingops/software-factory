"""Reading from a subprocess harness without hanging the tests (issue 90)."""

import select


def first_line(process, seconds=60):
    """The first line that a child writes to stdout. A child that stays silent is killed, and its output is the failure."""
    # select sees only what is still in the pipe, so call this once, before any other read.
    ready, _, _ = select.select([process.stdout], [], [], seconds)
    line = process.stdout.readline() if ready else ""
    if line:
        return line
    process.kill()
    output, errors = process.communicate()
    raise AssertionError("the child wrote no line within " + str(seconds) + " s; stdout: " + output + "; stderr: " + errors)
