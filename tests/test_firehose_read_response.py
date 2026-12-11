"""Tests for the end of a firehose read: the loader's last response after the data.

No phone is needed. FakeLoader plays the device behind two fake USB endpoints, and the
real usb_class and firehose code run on top of it.

A loader answers a <read> with an ACK (rawmode="true"), then the data, then a last
response. These tests change only that last response.
"""
import array
import hashlib
import logging
import re

import pytest
import usb.core

from edlclient.Library.Connection.usblib import usb_class
from edlclient.Library.firehose import firehose
from edlclient.Library.xmlparser import xmlparser

SECTOR = 512
ACK_GO = '<response value="ACK" rawmode="true" />'
ACK_DONE = '<response value="ACK" rawmode="false" />'
ACK_PLAIN = '<response value="ACK" />'  # an ACK without a rawmode attribute
NOTHING = None                          # the last response never arrives


def xml(body):
    return f'<?xml version="1.0" encoding="UTF-8" ?><data>{body}</data>'.encode()


class HostWouldHang(BaseException):
    """The host keeps reading an empty pipe. On a real cable that is a silent hang."""


class FakeLoader:
    def __init__(self, disk, last_response):
        self.disk = disk
        self.last_response = last_response
        self.to_host = []  # transfers the host has not read yet

    def receive(self, payload):
        if b"<read " not in payload:
            return
        start = int(re.search(rb'start_sector="(\d+)"', payload).group(1)) * SECTOR
        size = int(re.search(rb'num_partition_sectors="(\d+)"', payload).group(1)) * SECTOR
        self.to_host.append(xml(ACK_GO))
        self.to_host.append(self.disk[start:start + size])
        if self.last_response is not NOTHING:
            self.to_host.append(xml(self.last_response))


class FakeEndpointOut:
    def __init__(self, loader):
        self.loader = loader

    def write(self, data):
        self.loader.receive(bytes(data))
        return len(data) or 1


class FakeEndpointIn:
    wMaxPacketSize = 512

    def __init__(self, loader):
        self.loader = loader

    def read(self, buffer, timeout):
        queue = self.loader.to_host
        if not queue:
            # usbread() starts at 50 ms and adds 1 ms per retry. A timeout far above that
            # means it has been retrying on an empty pipe and would never stop.
            if timeout is not None and timeout > 150:
                raise HostWouldHang("the host keeps reading, but the device has nothing left to send")
            raise usb.core.USBError("Operation timed out", errno=110)
        count = min(len(buffer), len(queue[0]))
        buffer[:count] = array.array("B", queue[0][:count])
        if count == len(queue[0]):
            queue.pop(0)
        else:
            queue[0] = queue[0][count:]
        return count


def connect(disk, last_response):
    loader = FakeLoader(disk, last_response)
    cdc = usb_class(loglevel=logging.INFO)
    cdc.EP_IN = FakeEndpointIn(loader)
    cdc.EP_OUT = FakeEndpointOut(loader)
    cdc.maxsize = FakeEndpointIn.wMaxPacketSize
    cdc.timeout = 50  # what firehose.connect() sets on every platform
    cfg = firehose.Cfg()
    cfg.SECTOR_SIZE_IN_BYTES = SECTOR
    cfg.MemoryName = "eMMC"
    args = {"--memory": None, "--gpt-num-part-entries": 0, "--gpt-part-entry-size": 0,
            "--gpt-part-entry-start-lba": 0}
    return firehose(cdc=cdc, xml=xmlparser(), cfgobj=cfg, loglevel=logging.INFO, devicemodel="",
                    serial=0, skipresponse=False, luns=[0], args=args)


@pytest.fixture
def disk():
    """Every sector is different, so a wrong offset is caught."""
    return b"".join(hashlib.sha512(str(i).encode()).digest() * 8 for i in range(64))


@pytest.mark.parametrize("last_response", [ACK_DONE, ACK_PLAIN], ids=["rawmode-false", "no-rawmode"])
def test_buffer_read_returns_the_data(disk, last_response):
    """An ACK without rawmode="false" still means the read worked. It used to raise KeyError: 2."""
    fh = connect(disk, last_response)
    rsp = fh.cmd_read_buffer(0, 2, 4, False)
    assert rsp.resp
    assert bytes(rsp.data) == disk[2 * SECTOR:6 * SECTOR]


def test_buffer_read_without_a_last_response_fails_with_a_message(disk):
    """No last response: the read is reported as failed. It used to raise KeyError: 2."""
    fh = connect(disk, NOTHING)
    rsp = fh.cmd_read_buffer(0, 2, 4, False)
    assert not rsp.resp
    assert rsp.error and all(isinstance(line, str) for line in rsp.error)


def test_file_read_without_a_last_response_fails_with_a_message(disk, tmp_path):
    """The same for r, rs and rl, which go through cmd_read."""
    fh = connect(disk, NOTHING)
    assert fh.cmd_read(0, 2, 4, str(tmp_path / "dump.bin"), display=True) is False


def test_gpt_read_stays_on_the_normal_path(disk):
    """get_gpt treats any exception from its first read as "retry with skipresponse" and
    never turns that off again (#808). The KeyError used to trigger exactly that.
    """
    fh = connect(disk, ACK_PLAIN)
    fh.get_gpt(0, 0, 0, 0)
    assert fh.skipresponse is False
