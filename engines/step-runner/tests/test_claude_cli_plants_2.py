"""Test of agents/claude_cli.py: the planted defects of the runner, part 2 of 3. One of the files of the claude_cli test (#343), which share test_claude_cli.py.

    python engines/step-runner/tests/test_claude_cli_plants_2.py

The cases that each plant must fail and the table of plants are in test_claude_cli.py. Each plant puts one defect in a copy
of claude_cli.py and runs the test that must catch it against the copy.
"""
import unittest

from test_claude_cli import check_runner_plants, plants_of_part


class PlantedRunnerDefectsPart2(unittest.TestCase):
    def test_each_plant_fails_the_test_it_names(self):
        check_runner_plants(self, plants_of_part(__file__))


if __name__ == "__main__":
    unittest.main()
