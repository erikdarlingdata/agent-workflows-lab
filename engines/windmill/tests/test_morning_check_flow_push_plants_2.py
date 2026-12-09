"""Test of the Windmill wiring of the morning check: the plants of the checks of push.py, part 2 of 3. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_push_plants_2.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import unittest

from flow_support import (
    check_push_plants,
    plants_of_part,
)


class PushPlantsPart2(unittest.TestCase):
    def test_each_push_check_finds_a_push_with_one_guard_taken_out(self):
        check_push_plants(self, plants_of_part(__file__))


if __name__ == "__main__":
    unittest.main()
