"""A write step of the change review with its folders from the environment (test code, #191).

cr_write_note and cr_write_run_report write under reports/ of the repository (cr_common.NOTE_DIR, RUN_REPORT_DIR). A test must leave no
file there, so the flow driver runs the two steps through this file, which gives each its folder (CR_NOTE_DIR, CR_RUN_REPORT_DIR) and
then runs the real step. The kind is the name of the script that the step runner starts (the step runner gives a step no arguments, and
cr.main reads the first one as an input file):

    write_note_to.py        cr_write_note unchanged
    write_run_report_to.py  cr_write_run_report unchanged
    write_note_dies.py      cr_write_note, whose process ends with exit code 9 after it placed the files and before it printed: the
                            end of a kill or a crash. The step runner reads that as a step with no output (the files may be half
                            done, so the flow sends no finish_step and the key stays begun).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import cr_common as cr  # noqa: E402
import cr_write_note  # noqa: E402
import cr_write_run_report  # noqa: E402


def run_report():
    sys.exit(cr.main(lambda doc, config: cr_write_run_report.run(doc, config, report_dir=os.environ["CR_RUN_REPORT_DIR"])))


def run_note(dies=False):
    def note(doc, config):
        answer = cr_write_note.run(doc, config, note_dir=os.environ["CR_NOTE_DIR"])
        if dies:
            os._exit(9)
        return answer
    sys.exit(cr.main(note))
