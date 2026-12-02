# Copyright (C) 2021 - 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
#
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

from dataclasses import dataclass
from enum import IntEnum
import queue
from typing import Protocol, Union

from ansys.systemcoupling.core.charts.chart_datatypes import (
    InterfaceInfo,
    SeriesData,
    TimestepBeginData,
    TimestepData,
    TimestepEndData,
)
from ansys.systemcoupling.core.util.logging import LOG


class PlotterProtocol(Protocol):
    def set_metadata(self, metadata: InterfaceInfo): ...
    def set_timestep_data(self, timestep_data: TimestepData): ...
    def set_timestep_begin_data(self, timestep_begin_data: TimestepBeginData): ...
    def set_timestep_end_data(self, timestep_end_data: TimestepEndData): ...
    def update_line_series(self, series_data: SeriesData): ...
    def close(self): ...


class MsgType(IntEnum):
    NO_DATA_AVAILABLE = 1
    END_OF_DATA = 2
    CLOSE_PLOT = 3
    METADATA = 4
    TIMESTEP_BEGIN_DATA = 5
    TIMESTEP_END_DATA = 6
    TIMESTEP_DATA = 7
    SERIES_DATA = 8


@dataclass
class Message:
    type: MsgType
    data: Union[InterfaceInfo, TimestepData, SeriesData, None] = None


class MessageDispatcher:
    def __init__(self):
        self._q = queue.Queue()

    def set_plotter(self, plotter: PlotterProtocol):
        self._plotter = plotter

    def put_msg(self, msg: Message):
        LOG.debug("put message of type: %s", msg.type.name)
        self._q.put(msg)

    def dispatch_messages(self):
        while True:
            try:
                msg: Message = self._q.get(timeout=0.001)
                LOG.debug("dispatch message of type: %s", msg.type.name)
                match msg.type:
                    case MsgType.METADATA:
                        self._plotter.set_metadata(msg.data)
                    case MsgType.TIMESTEP_BEGIN_DATA:
                        self._plotter.set_timestep_begin_data(msg.data)
                    case MsgType.TIMESTEP_END_DATA:
                        self._plotter.set_timestep_end_data(msg.data)
                    case MsgType.TIMESTEP_DATA:
                        self._plotter.set_timestep_data(msg.data)
                    case MsgType.SERIES_DATA:
                        LOG.debug("  series data has length: %s", len(msg.data.data))
                        self._plotter.update_line_series(msg.data)
                    case MsgType.END_OF_DATA | MsgType.NO_DATA_AVAILABLE:
                        return
                    case MsgType.CLOSE_PLOT:
                        self._plotter.close()
            except queue.Empty:
                return
