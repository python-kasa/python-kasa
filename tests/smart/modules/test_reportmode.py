from kasa import Module
from kasa.smart import SmartDevice

from ...device_fixtures import parametrize


@parametrize(
    "reports mode", component_filter="report_mode", protocol_filter={"SMART.CHILD"}
)
async def test_report_interval(dev: SmartDevice) -> None:
    """Expose the report interval only when the device supplies a reading."""
    if "report_interval" not in dev.sys_info:
        # The KE110 advertises report_mode but omits the interval.
        assert Module.ReportMode not in dev.modules
        assert "report_interval" not in dev.features
        return

    interval = dev.sys_info["report_interval"]
    assert dev.modules[Module.ReportMode].report_interval == interval
    assert dev.features["report_interval"].value == interval
