"""get_iceboards() with no targets and a lane type returns every board with all its lanes.

Ported from vb/hirax/ct ca6f4923 (its set_fpga_data_capture part). With no targets,
get_iceboards returned the board list even when a lane type was asked for, so
``get_iceboards(None, lane_type='chan').items()`` gave (index, board) pairs and every caller
that iterates ``for ib, channels in ...items()`` (set_fpga_data_capture, the gain capture setup,
compute_direct_gains) crashed when called without targets.
"""
import asyncio
from types import SimpleNamespace

from wtl.namespace import NameSpace

from pychfpga.fpga_array import FPGAArray
from pychfpga.fpga_master import FPGAMaster


class _Board:
    def __init__(self, crate, slot):
        self.id = (crate, slot)
        self.capture_calls = []

    def get_id(self, *args, **kwargs):
        return self.id

    def get_channels(self):
        return [0, 1]

    def set_data_capture(self, **kwargs):
        self.capture_calls.append(kwargs)


def _array(*boards):
    array = object.__new__(FPGAArray)
    array.ib = list(boards)
    return array


def test_no_targets_with_a_lane_type_gives_every_board_and_lane():
    a, b = _Board(0, 1), _Board(0, 2)

    result = _array(a, b).get_iceboards(None, lane_type='chan')

    assert result == {a: {0, 1}, b: {0, 1}}


def test_no_targets_without_a_lane_type_still_gives_the_board_list():
    a = _Board(0, 1)
    array = _array(a)

    assert array.get_iceboards(None) is array.ib


def test_set_capture_without_targets_uses_all_board_channels():
    board = _Board(0, 9)
    master = object.__new__(FPGAMaster)
    master.fpgas = _array(board)
    master.config = NameSpace({'fpga': {'raw_data_capture': {'capture_source': 'adc'}}})

    asyncio.run(master.set_fpga_data_capture(capture_rate=17, source='adc'))

    assert board.capture_calls == [dict(channels={0, 1}, sub_period=17, source='adc')]
