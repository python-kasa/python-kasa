"""Parse pcaps for TP-Link communications."""

import json
from collections import Counter, defaultdict
from pprint import pformat as pf

import click
import dpkt
from dpkt.ethernet import ETH_TYPE_IP, Ethernet

from kasa.cli.main import echo
from kasa.transports.xortransport import XorEncryption

SEQ_MOD = 2**32
# Larger lengths mean the stream is out of sync, not a real message
MAX_MESSAGE_LENGTH = 2**20


def _parse_payload(data):
    """Decrypt one message and yield its json payload."""
    try:
        decrypted = XorEncryption.decrypt(data)
    except Exception as ex:
        echo(f"[red]Unable to decrypt the data, ignoring: {ex}[/red]")
        return

    if not decrypted:  # skip empty payloads
        return

    try:
        json_payload = json.loads(decrypted)
    except Exception as ex:
        echo(f"[red]Unable to parse payload '{decrypted}', ignoring: {ex}[/red]")
        return

    if not json_payload:  # ignore empty payloads
        echo("[red]Got empty payload, ignoring[/red]")
        return

    yield json_payload


def read_payloads_from_file(file):
    """Read the given pcap file and yield json payloads."""
    pcap = dpkt.pcap.Reader(file)
    # TCP data of each connection direction, reassembled from its segments
    streams: dict[tuple, bytearray] = defaultdict(bytearray)
    next_seq: dict[tuple, int] = {}
    for _ts, pkt in pcap:
        eth = Ethernet(pkt)
        if eth.type != ETH_TYPE_IP:
            continue

        ip = eth.data
        # Follow-up IP fragments have no TCP or UDP header, so dpkt leaves
        # their payload unparsed
        if not isinstance(ip, dpkt.ip.IP) or not isinstance(
            ip.data, (dpkt.tcp.TCP, dpkt.udp.UDP)
        ):
            continue
        transport = ip.data

        if transport.sport != 9999 and transport.dport != 9999:
            continue

        if isinstance(transport, dpkt.udp.UDP):
            # Each UDP discovery datagram is one message without a length header
            yield from _parse_payload(transport.data)
            continue

        data = transport.data
        if not data:
            continue

        flow = (ip.src, transport.sport, ip.dst, transport.dport)
        stream = streams[flow]
        if flow in next_seq:
            ahead = (transport.seq - next_seq[flow]) % SEQ_MOD
            if ahead >= SEQ_MOD // 2:  # starts before the data we already have
                already_seen = SEQ_MOD - ahead
                if already_seen >= len(data):
                    continue  # a retransmission
                data = data[already_seen:]
            elif ahead:
                echo("[red]TCP data missing from the capture, skipping it[/red]")
                stream.clear()
        next_seq[flow] = (transport.seq + len(transport.data)) % SEQ_MOD
        stream += data

        # Each TCP message starts with a 4-byte length header
        while len(stream) >= 4:
            length = int.from_bytes(stream[:4], "big")
            if length > MAX_MESSAGE_LENGTH:
                echo("[red]Lost track of the TCP messages, skipping data[/red]")
                stream.clear()
                break
            if len(stream) < 4 + length:
                break  # wait for the rest of the message
            message = bytes(stream[4 : 4 + length])
            del stream[: 4 + length]
            yield from _parse_payload(message)

    if any(streams.values()):
        echo("[red]The capture ends inside a TCP message, ignoring it[/red]")


@click.command()
@click.argument("file", type=click.File("rb"))
def parse_pcap(file):
    """Parse pcap file and pretty print the communications and some statistics."""
    seen_items = defaultdict(Counter)

    for json_payload in read_payloads_from_file(file):
        context = json_payload.pop("context", "")
        for module, cmds in json_payload.items():
            seen_items["modules"][module] += 1
            if "err_code" in cmds:
                echo(f"[red]Got error for module: {cmds}[/red]")
                continue

            for cmd, response in cmds.items():
                seen_items["commands"][cmd] += 1
                seen_items["full_command"][f"{module}.{cmd}"] += 1
                if response is None:
                    continue
                direction = ">>"
                if response is None:
                    echo(f"got none as response for {cmd} %s, weird?")
                    continue
                is_success = "[green]+[/green]"
                if "err_code" in response:
                    direction = "<<"
                    if response["err_code"] != 0:
                        seen_items["errorcodes"][response["err_code"]] += 1
                        seen_items["errors"][response["err_msg"]] += 1
                        is_success = "[red]![/red]"

                context_str = f" [ctx: {context}]" if context else ""

                echo(
                    f"[{is_success}] {direction}{context_str} {module}.{cmd}:"
                    f" {pf(response)}"
                )

    echo(pf(seen_items))


if __name__ == "__main__":
    parse_pcap()
