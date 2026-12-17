import json
import logging

import pytest
import pytest_mock
from pytest_mock import MockerFixture

from kasa.exceptions import (
    SMART_RETRYABLE_ERRORS,
    DeviceError,
    KasaException,
    SmartErrorCode,
    TimeoutError,
)
from kasa.protocols.smartcamprotocol import SmartCamProtocol
from kasa.protocols.smartprotocol import SmartProtocol, _ChildProtocolWrapper
from kasa.smart import SmartDevice

from ..conftest import device_smart
from ..fakeprotocol_smart import FakeSmartTransport
from ..fakeprotocol_smartcam import FakeSmartCamTransport

DUMMY_QUERY = {"foobar": {"foo": "bar", "bar": "foo"}}
DUMMY_MULTIPLE_QUERY = {
    "foobar": {"foo": "bar", "bar": "foo"},
    "barfoo": {"foo": "bar", "bar": "foo"},
}
ERRORS = [e for e in SmartErrorCode if e != 0]


async def test_smart_queries(
    dummy_protocol: SmartProtocol, mocker: pytest_mock.MockerFixture
) -> None:
    mock_response = {"result": {"great": "success"}, "error_code": 0}

    mocker.patch.object(dummy_protocol._transport, "send", return_value=mock_response)
    # test sending a method name as a string
    resp = await dummy_protocol.query("foobar")
    assert "foobar" in resp
    assert resp["foobar"] == mock_response["result"]

    # test sending a method name as a dict
    resp = await dummy_protocol.query(DUMMY_QUERY)
    assert "foobar" in resp
    assert resp["foobar"] == mock_response["result"]


@pytest.mark.parametrize("error_code", ERRORS, ids=lambda e: e.name)
async def test_smart_device_errors(
    dummy_protocol: SmartProtocol, mocker: MockerFixture, error_code: SmartErrorCode
) -> None:
    mock_response = {"result": {"great": "success"}, "error_code": error_code.value}

    send_mock = mocker.patch.object(
        dummy_protocol._transport, "send", return_value=mock_response
    )

    with pytest.raises(KasaException):
        await dummy_protocol.query(DUMMY_QUERY, retry_count=2)

    expected_calls = 3 if error_code in SMART_RETRYABLE_ERRORS else 1
    assert send_mock.call_count == expected_calls


@pytest.mark.parametrize("error_code", [-13333, 13333])
@pytest.mark.xdist_group(name="caplog")
async def test_smart_device_unknown_errors(
    dummy_protocol: SmartProtocol,
    mocker: MockerFixture,
    error_code: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test handling of unknown error codes."""
    mock_response = {"result": {"great": "success"}, "error_code": error_code}

    send_mock = mocker.patch.object(
        dummy_protocol._transport, "send", return_value=mock_response
    )

    with pytest.raises(KasaException):  # noqa: PT012
        res = await dummy_protocol.query(DUMMY_QUERY)
        assert res is SmartErrorCode.INTERNAL_UNKNOWN_ERROR

    send_mock.assert_called_once()
    assert f"received unknown error code: {error_code}" in caplog.text


@pytest.mark.parametrize("error_code", ERRORS, ids=lambda e: e.name)
async def test_smart_device_errors_in_multiple_request(
    dummy_protocol: SmartProtocol, mocker: MockerFixture, error_code: SmartErrorCode
) -> None:
    mock_request = {
        "foobar1": {"foo": "bar", "bar": "foo"},
        "foobar2": {"foo": "bar", "bar": "foo"},
        "foobar3": {"foo": "bar", "bar": "foo"},
    }
    mock_response = {
        "result": {
            "responses": [
                {"method": "foobar1", "result": {"great": "success"}, "error_code": 0},
                {
                    "method": "foobar2",
                    "result": {"great": "success"},
                    "error_code": error_code.value,
                },
                {"method": "foobar3", "result": {"great": "success"}, "error_code": 0},
            ]
        },
        "error_code": 0,
    }

    send_mock = mocker.patch.object(
        dummy_protocol._transport, "send", return_value=mock_response
    )

    resp_dict = await dummy_protocol.query(mock_request, retry_count=2)
    assert resp_dict["foobar2"] == error_code
    assert send_mock.call_count == 1
    assert len(resp_dict) == len(mock_request)


@pytest.mark.parametrize("request_size", [1, 3, 5, 10])
@pytest.mark.parametrize("batch_size", [1, 2, 3, 4, 5])
async def test_smart_device_multiple_request(
    dummy_protocol: SmartProtocol,
    mocker: MockerFixture,
    request_size: int,
    batch_size: int,
) -> None:
    requests = {}
    mock_response: dict = {
        "result": {"responses": []},
        "error_code": 0,
    }
    for i in range(request_size):
        method = f"get_method_{i}"
        requests[method] = {"foo": "bar", "bar": "foo"}
        mock_response["result"]["responses"].append(
            {"method": method, "result": {"great": "success"}, "error_code": 0}
        )

    send_mock = mocker.patch.object(
        dummy_protocol._transport, "send", return_value=mock_response
    )
    dummy_protocol._multi_request_batch_size = batch_size

    await dummy_protocol.query(requests, retry_count=0)
    expected_count = int(request_size / batch_size) + (request_size % batch_size > 0)
    assert send_mock.call_count == expected_count


async def test_smart_device_multiple_request_json_decode_failure(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test the logic to disable multiple requests on JSON_DECODE_FAIL_ERROR."""
    requests = {}
    mock_responses = []

    mock_json_error = {
        "result": {"responses": []},
        "error_code": SmartErrorCode.JSON_DECODE_FAIL_ERROR.value,
    }
    for i in range(10):
        method = f"get_method_{i}"
        requests[method] = {"foo": "bar", "bar": "foo"}
        mock_responses.append(
            {"method": method, "result": {"great": "success"}, "error_code": 0}
        )

    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[mock_json_error, *mock_responses],
    )
    dummy_protocol._multi_request_batch_size = 5
    assert dummy_protocol._multi_request_batch_size == 5
    await dummy_protocol.query(requests, retry_count=1)
    assert dummy_protocol._multi_request_batch_size == 1
    # Call count should be the first error + number of requests
    assert send_mock.call_count == len(requests) + 1


async def test_smart_device_multiple_request_json_decode_failure_twice(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test the logic to disable multiple requests on JSON_DECODE_FAIL_ERROR."""
    requests = {}

    mock_json_error = {
        "result": {"responses": []},
        "error_code": SmartErrorCode.JSON_DECODE_FAIL_ERROR.value,
    }
    for i in range(10):
        method = f"get_method_{i}"
        requests[method] = {"foo": "bar", "bar": "foo"}

    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[mock_json_error, KasaException],
    )
    dummy_protocol._multi_request_batch_size = 5
    with pytest.raises(KasaException):
        await dummy_protocol.query(requests, retry_count=1)
    assert dummy_protocol._multi_request_batch_size == 1

    assert send_mock.call_count == 2


async def test_smart_device_multiple_request_non_json_decode_failure(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test the logic to disable multiple requests on JSON_DECODE_FAIL_ERROR.

    Ensure other exception types behave as expected.
    """
    requests = {}

    mock_json_error = {
        "result": {"responses": []},
        "error_code": SmartErrorCode.UNKNOWN_METHOD_ERROR.value,
    }
    for i in range(10):
        method = f"get_method_{i}"
        requests[method] = {"foo": "bar", "bar": "foo"}

    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[mock_json_error, KasaException],
    )
    dummy_protocol._multi_request_batch_size = 5
    with pytest.raises(DeviceError):
        await dummy_protocol.query(requests, retry_count=1)
    assert dummy_protocol._multi_request_batch_size == 5

    assert send_mock.call_count == 1


async def test_smart_device_multiple_request_timeout(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that a timed out multi request disables batching and retries."""
    requests = {}
    mock_responses = []
    for i in range(10):
        method = f"get_method_{i}"
        requests[method] = {"foo": "bar", "bar": "foo"}
        mock_responses.append(
            {"method": method, "result": {"great": "success"}, "error_code": 0}
        )

    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[TimeoutError("Simulated timeout"), *mock_responses],
    )
    mocker.patch("asyncio.sleep")
    dummy_protocol._multi_request_batch_size = 5
    resp = await dummy_protocol.query(requests, retry_count=1)
    assert dummy_protocol._multi_request_batch_size == 1
    assert resp == {method: {"great": "success"} for method in requests}
    # Call count should be the timed out batch + number of requests
    assert send_mock.call_count == len(requests) + 1


async def test_smart_device_multiple_request_timeout_single_requests(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that timeouts on single requests are still retried and raised."""
    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=TimeoutError("Simulated timeout"),
    )
    mocker.patch("asyncio.sleep")
    dummy_protocol._multi_request_batch_size = 1
    with pytest.raises(TimeoutError):
        await dummy_protocol.query(DUMMY_MULTIPLE_QUERY, retry_count=2)
    assert dummy_protocol._multi_request_batch_size == 1
    assert send_mock.call_count == 3


def _batch_response(methods) -> dict:
    return {
        "result": {
            "responses": [
                {"method": method, "result": {"great": "success"}, "error_code": 0}
                for method in methods
            ]
        },
        "error_code": 0,
    }


async def test_smart_device_multiple_request_timeout_answered_batch_keeps_batching(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that a timeout on a batch answered before keeps batching.

    The device has shown it answers this batch, so the timeout is a network
    problem and batching must stay on once the network is back.
    """
    requests = {f"get_method_{i}": {"foo": "bar"} for i in range(3)}
    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[
            _batch_response(requests),
            TimeoutError("Simulated timeout"),
            _batch_response(requests),
        ],
    )
    mocker.patch("asyncio.sleep")
    dummy_protocol._multi_request_batch_size = 5
    await dummy_protocol.query(requests, retry_count=1)
    resp = await dummy_protocol.query(requests, retry_count=1)
    assert resp == {method: {"great": "success"} for method in requests}
    assert dummy_protocol._multi_request_batch_size == 5
    assert send_mock.call_count == 3
    for call in send_mock.call_args_list:
        assert json.loads(call.args[0])["method"] == "multipleRequest"


async def test_smart_device_multiple_request_timeout_answered_batch_gives_up(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that repeated timeouts on an answered batch raise and keep batching."""
    requests = {f"get_method_{i}": {"foo": "bar"} for i in range(3)}
    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[
            _batch_response(requests),
            *[TimeoutError("Simulated timeout")] * 3,
        ],
    )
    mocker.patch("asyncio.sleep")
    dummy_protocol._multi_request_batch_size = 5
    await dummy_protocol.query(requests, retry_count=2)
    with pytest.raises(TimeoutError):
        await dummy_protocol.query(requests, retry_count=2)
    assert dummy_protocol._multi_request_batch_size == 5
    # The answered batch + the first try and two retries of the second query
    assert send_mock.call_count == 4


async def test_smart_device_multiple_request_timeout_new_mix_of_answered_methods(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that a batch of methods each answered before keeps batching.

    Which modules a poll queries varies, so a batch can be a new mix of methods
    the device has all answered in earlier batches.
    """
    first = {f"get_method_{i}": {"foo": "bar"} for i in range(3)}
    second = {"get_method_0": {"foo": "bar"}, "get_method_2": {"foo": "bar"}}
    mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[
            _batch_response(first),
            TimeoutError("Simulated timeout"),
            _batch_response(second),
        ],
    )
    mocker.patch("asyncio.sleep")
    dummy_protocol._multi_request_batch_size = 5
    await dummy_protocol.query(first, retry_count=1)
    resp = await dummy_protocol.query(second, retry_count=1)
    assert resp == {method: {"great": "success"} for method in second}
    assert dummy_protocol._multi_request_batch_size == 5


async def test_smart_device_multiple_request_timeout_with_unanswered_method(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that a batch with a method never answered in a batch still falls back.

    This is the P300 case: an answered batch first, then a batch the device
    never answers.
    """
    first = {f"get_method_{i}": {"foo": "bar"} for i in range(3)}
    second = {"get_method_0": {"foo": "bar"}, "get_new_method": {"foo": "bar"}}
    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[
            _batch_response(first),
            TimeoutError("Simulated timeout"),
            *[
                {"method": method, "result": {"great": "success"}, "error_code": 0}
                for method in second
            ],
        ],
    )
    mocker.patch("asyncio.sleep")
    dummy_protocol._multi_request_batch_size = 5
    await dummy_protocol.query(first, retry_count=1)
    resp = await dummy_protocol.query(second, retry_count=1)
    assert resp == {method: {"great": "success"} for method in second}
    assert dummy_protocol._multi_request_batch_size == 1
    assert send_mock.call_count == 4


async def test_smart_device_multiple_request_timeout_after_error_response(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that a batch answered with an error code does not count as answered."""
    requests = {f"get_method_{i}": {"foo": "bar"} for i in range(3)}
    single_responses = [
        {"method": method, "result": {"great": "success"}, "error_code": 0}
        for method in requests
    ]
    mocker.patch.object(
        dummy_protocol._transport,
        "send",
        side_effect=[
            {"error_code": SmartErrorCode.PARAMS_ERROR.value},
            TimeoutError("Simulated timeout"),
            *single_responses,
        ],
    )
    mocker.patch("asyncio.sleep")
    dummy_protocol._multi_request_batch_size = 5
    with pytest.raises(DeviceError):
        await dummy_protocol.query(requests, retry_count=1)
    resp = await dummy_protocol.query(requests, retry_count=1)
    assert resp == {method: {"great": "success"} for method in requests}
    assert dummy_protocol._multi_request_batch_size == 1


async def test_smart_device_multiple_request_child_lists_timeout(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test devices that do not respond to batched child list requests.

    The P300(EU) 1.0.7 firmware never answers a multipleRequest containing both
    get_child_device_component_list and get_child_device_list, while each
    request sent on its own succeeds.
    """
    child_list_methods = {"get_child_device_component_list", "get_child_device_list"}
    results = {
        "get_child_device_component_list": {
            "child_component_list": [],
            "start_index": 0,
            "sum": 0,
        },
        "get_child_device_list": {
            "child_device_list": [],
            "start_index": 0,
            "sum": 0,
        },
    }

    async def _send(request: str) -> dict:
        req = json.loads(request)
        if req["method"] != "multipleRequest":
            return {"result": results[req["method"]], "error_code": 0}
        methods = {r["method"] for r in req["params"]["requests"]}
        if child_list_methods <= methods:
            raise TimeoutError("Simulated timeout")
        return {
            "result": {
                "responses": [
                    {"method": m, "result": results[m], "error_code": 0}
                    for m in methods
                ]
            },
            "error_code": 0,
        }

    send_mock = mocker.patch.object(
        dummy_protocol._transport, "send", side_effect=_send
    )
    mocker.patch("asyncio.sleep")
    assert dummy_protocol._multi_request_batch_size == 5
    resp = await dummy_protocol.query(dict.fromkeys(child_list_methods))
    assert resp == results
    assert dummy_protocol._multi_request_batch_size == 1
    # The timed out batch + one single request per method
    assert send_mock.call_count == 3


async def test_smartcam_multiple_request_timeout_keeps_batching(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that a timeout does not disable batching for smartcam devices."""
    protocol = SmartCamProtocol(transport=dummy_protocol._transport)
    requests = {f"get_method_{i}": {"foo": "bar"} for i in range(3)}
    batch_response = {
        "result": {
            "responses": [
                {"method": method, "result": {"great": "success"}, "error_code": 0}
                for method in requests
            ]
        },
        "error_code": 0,
    }

    send_mock = mocker.patch.object(
        protocol._transport,
        "send",
        side_effect=[TimeoutError("Simulated timeout"), batch_response],
    )
    mocker.patch("asyncio.sleep")
    batch_size = protocol._multi_request_batch_size
    assert batch_size > 1
    resp = await protocol.query(requests, retry_count=1)
    assert resp == {method: {"great": "success"} for method in requests}
    assert protocol._multi_request_batch_size == batch_size
    # The timed out batch + the retried batch, no single requests
    assert send_mock.call_count == 2
    for call in send_mock.call_args_list:
        assert json.loads(call.args[0])["method"] == "multipleRequest"


async def test_childdevicewrapper_unwrapping(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that responseData gets unwrapped correctly."""
    wrapped_protocol = _ChildProtocolWrapper("dummyid", dummy_protocol)
    mock_response = {"error_code": 0, "result": {"responseData": {"error_code": 0}}}

    mocker.patch.object(wrapped_protocol._transport, "send", return_value=mock_response)
    res = await wrapped_protocol.query(DUMMY_QUERY)
    assert res == {"foobar": None}


async def test_childdevicewrapper_unwrapping_with_payload(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    wrapped_protocol = _ChildProtocolWrapper("dummyid", dummy_protocol)
    mock_response = {
        "error_code": 0,
        "result": {"responseData": {"error_code": 0, "result": {"bar": "bar"}}},
    }
    mocker.patch.object(wrapped_protocol._transport, "send", return_value=mock_response)
    res = await wrapped_protocol.query(DUMMY_QUERY)
    assert res == {"foobar": {"bar": "bar"}}


async def test_childdevicewrapper_error(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that errors inside the responseData payload cause an exception."""
    wrapped_protocol = _ChildProtocolWrapper("dummyid", dummy_protocol)
    mock_response = {"error_code": 0, "result": {"responseData": {"error_code": -1001}}}

    mocker.patch.object(wrapped_protocol._transport, "send", return_value=mock_response)
    with pytest.raises(KasaException):
        await wrapped_protocol.query(DUMMY_QUERY)


async def test_childdevicewrapper_unwrapping_multiplerequest(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that unwrapping multiplerequest works correctly."""
    mock_response = {
        "error_code": 0,
        "result": {
            "responseData": {
                "result": {
                    "responses": [
                        {
                            "error_code": 0,
                            "method": "get_device_info",
                            "result": {"foo": "bar"},
                        },
                        {
                            "error_code": 0,
                            "method": "second_command",
                            "result": {"bar": "foo"},
                        },
                    ]
                }
            }
        },
    }
    wrapped_protocol = _ChildProtocolWrapper("dummyid", dummy_protocol)
    mocker.patch.object(wrapped_protocol._transport, "send", return_value=mock_response)
    resp = await wrapped_protocol.query(DUMMY_QUERY)
    assert resp == {"get_device_info": {"foo": "bar"}, "second_command": {"bar": "foo"}}


async def test_childdevicewrapper_multiplerequest_error(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that errors inside multipleRequest response of responseData raise an exception."""
    mock_response = {
        "error_code": 0,
        "result": {
            "responseData": {
                "result": {
                    "responses": [
                        {
                            "error_code": 0,
                            "method": "get_device_info",
                            "result": {"foo": "bar"},
                        },
                        {"error_code": -1001, "method": "invalid_command"},
                    ]
                }
            }
        },
    }
    wrapped_protocol = _ChildProtocolWrapper("dummyid", dummy_protocol)
    mocker.patch.object(wrapped_protocol._transport, "send", return_value=mock_response)
    res = await wrapped_protocol.query(DUMMY_QUERY)
    assert res["get_device_info"] == {"foo": "bar"}
    assert res["invalid_command"] == SmartErrorCode(-1001)


@pytest.mark.parametrize("list_sum", [5, 10, 30])
@pytest.mark.parametrize("batch_size", [1, 2, 3, 50])
async def test_smart_protocol_lists_single_request(
    mocker: MockerFixture, list_sum: int, batch_size: int
) -> None:
    child_device_list = [{"foo": i} for i in range(list_sum)]
    response = {
        "get_child_device_list": {
            "child_device_list": child_device_list,
            "start_index": 0,
            "sum": list_sum,
        }
    }
    request = {"get_child_device_list": None}

    ft = FakeSmartTransport(
        response,
        "foobar",
        list_return_size=batch_size,
        component_nego_not_included=True,
        get_child_fixtures=False,
    )
    protocol = SmartProtocol(transport=ft)
    query_spy = mocker.spy(protocol, "_execute_query")
    resp = await protocol.query(request)
    expected_count = int(list_sum / batch_size) + (1 if list_sum % batch_size else 0)
    assert query_spy.call_count == expected_count
    assert resp == response


@pytest.mark.parametrize("list_sum", [5, 10, 30])
@pytest.mark.parametrize("batch_size", [1, 2, 3, 50])
@pytest.mark.parametrize("multi_request_batch_size", [5, 1])
async def test_smart_protocol_lists_multiple_request(
    mocker: MockerFixture, list_sum: int, batch_size: int, multi_request_batch_size: int
) -> None:
    child_list = [{"foo": i} for i in range(list_sum)]
    response = {
        "get_child_device_list": {
            "child_device_list": child_list,
            "start_index": 0,
            "sum": list_sum,
        },
        "get_child_device_component_list": {
            "child_component_list": child_list,
            "start_index": 0,
            "sum": list_sum,
        },
    }
    request = {"get_child_device_list": None, "get_child_device_component_list": None}

    ft = FakeSmartTransport(
        response,
        "foobar",
        list_return_size=batch_size,
        component_nego_not_included=True,
        get_child_fixtures=False,
    )
    protocol = SmartProtocol(transport=ft)
    protocol._multi_request_batch_size = multi_request_batch_size
    query_spy = mocker.spy(protocol, "_execute_query")
    resp = await protocol.query(request)
    expected_count = 1 + 2 * (
        int(list_sum / batch_size) + (0 if list_sum % batch_size else -1)
    )
    assert query_spy.call_count == expected_count
    assert resp == response


@pytest.mark.parametrize("list_sum", [5, 10, 30])
@pytest.mark.parametrize("batch_size", [1, 2, 3, 50])
async def test_smartcam_protocol_list_request(
    mocker: MockerFixture, list_sum: int, batch_size: int
) -> None:
    """Test smartcam protocol list handling for lists."""
    child_list = [{"foo": i} for i in range(list_sum)]

    response = {
        "getChildDeviceList": {
            "child_device_list": child_list,
            "start_index": 0,
            "sum": list_sum,
        },
        "getChildDeviceComponentList": {
            "child_component_list": child_list,
            "start_index": 0,
            "sum": list_sum,
        },
    }
    request = {
        "getChildDeviceList": {"childControl": {"start_index": 0}},
        "getChildDeviceComponentList": {"childControl": {"start_index": 0}},
    }

    ft = FakeSmartCamTransport(
        response,
        "foobar",
        list_return_size=batch_size,
        components_not_included=True,
        get_child_fixtures=False,
    )
    protocol = SmartCamProtocol(transport=ft)
    query_spy = mocker.spy(protocol, "_execute_query")
    resp = await protocol.query(request)
    expected_count = 1 + 2 * (
        int(list_sum / batch_size) + (0 if list_sum % batch_size else -1)
    )
    assert query_spy.call_count == expected_count
    assert resp == response


async def test_incomplete_list(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Test for handling incomplete lists returned from queries."""
    info = {
        "get_preset_rules": {
            "start_index": 0,
            "states": [
                {
                    "brightness": 50,
                },
                {
                    "brightness": 100,
                },
            ],
            "sum": 7,
        }
    }
    caplog.set_level(logging.ERROR)
    transport = FakeSmartTransport(
        info,
        "dummy-name",
        component_nego_not_included=True,
        warn_fixture_missing_methods=False,
    )
    protocol = SmartProtocol(transport=transport)
    resp = await protocol.query({"get_preset_rules": None})
    assert resp
    assert resp["get_preset_rules"]["sum"] == 2  # FakeTransport fixes sum
    assert caplog.text == ""

    # Test behaviour without FakeTranport fix
    transport = FakeSmartTransport(
        info,
        "dummy-name",
        component_nego_not_included=True,
        warn_fixture_missing_methods=False,
        fix_incomplete_fixture_lists=False,
    )
    protocol = SmartProtocol(transport=transport)
    resp = await protocol.query({"get_preset_rules": None})
    assert resp["get_preset_rules"]["sum"] == 7
    assert (
        "Device 127.0.0.123 returned empty results list for method get_preset_rules"
        in caplog.text
    )


@device_smart
@pytest.mark.xdist_group(name="caplog")
async def test_smart_queries_redaction(
    dev: SmartDevice, caplog: pytest.LogCaptureFixture
) -> None:
    """Test query sensitive info redaction."""
    if isinstance(dev.protocol._transport, FakeSmartTransport):
        device_id = "123456789ABCDEF"
        dev.protocol._transport.info["get_device_info"]["device_id"] = device_id
    else:  # real device
        device_id = dev.device_id

    # Info no message logging
    caplog.set_level(logging.INFO)
    await dev.update()
    assert device_id not in caplog.text

    caplog.set_level(logging.DEBUG)

    # Debug no redaction
    caplog.clear()
    dev.protocol._redact_data = False
    await dev.update()
    assert device_id in caplog.text

    # Debug redaction
    caplog.clear()
    dev.protocol._redact_data = True
    await dev.update()
    assert device_id not in caplog.text
    assert "REDACTED_" + device_id[9::] in caplog.text


async def test_no_method_returned_multiple(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Test protocol handles multiple requests that don't return the method."""
    req = {
        "getDeviceInfo": {"device_info": {"name": ["basic_info", "info"]}},
        "getAppComponentList": {"app_component": {"name": "app_component_list"}},
    }
    res = {
        "result": {
            "responses": [
                {
                    "method": "getDeviceInfo",
                    "result": {
                        "device_info": {
                            "basic_info": {
                                "device_model": "C210",
                            },
                        }
                    },
                    "error_code": 0,
                },
                {
                    "result": {"app_component": {"app_component_list": []}},
                    "error_code": 0,
                },
            ]
        },
        "error_code": 0,
    }

    transport = FakeSmartCamTransport(
        {},
        "dummy-name",
        components_not_included=True,
    )
    protocol = SmartProtocol(transport=transport)
    mocker.patch.object(protocol._transport, "send", return_value=res)
    await protocol.query(req)
    assert "No method key in response" in caplog.text
    caplog.clear()
    await protocol.query(req)
    assert "No method key in response" not in caplog.text


async def test_no_multiple_methods(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Test protocol sends NO_MULTI methods as single call."""
    req = {
        "getDeviceInfo": {"device_info": {"name": ["basic_info", "info"]}},
        "getConnectStatus": {"onboarding": {"get_connect_status": {}}},
    }
    info = {
        "getDeviceInfo": {
            "device_info": {
                "basic_info": {
                    "avatar": "Home",
                }
            }
        },
        "getConnectStatus": {
            "onboarding": {
                "get_connect_status": {"current_ssid": "", "err_code": 0, "status": 0}
            }
        },
    }
    transport = FakeSmartCamTransport(
        info,
        "dummy-name",
        components_not_included=True,
    )
    protocol = SmartProtocol(transport=transport)
    send_spy = mocker.spy(protocol._transport, "send")
    await protocol.query(req)
    assert send_spy.call_count == 2


async def test_smart_protocol_lists_requeried_after_batch_error() -> None:
    """Test that a list requeried after an error in its batch is complete."""
    child_list = {
        "child_device_list": [{"foo": i} for i in range(30)],
        "start_index": 0,
        "sum": 30,
    }
    ft = FakeSmartTransport(
        {"get_child_device_list": child_list},
        "foobar",
        component_nego_not_included=True,
        get_child_fixtures=False,
        warn_fixture_missing_methods=False,
    )
    protocol = SmartProtocol(transport=ft)
    resp = await protocol.query({"get_foo": None, "get_child_device_list": None})
    assert resp["get_child_device_list"] == child_list


async def test_force_single_method_leaves_no_empty_batch(
    dummy_protocol: SmartProtocol, mocker: MockerFixture
) -> None:
    """Test that a method sent on its own does not add an empty batch."""
    dummy_protocol._multi_request_batch_size = 5
    methods = [f"get_method_{i}" for i in range(5)]
    responses = [{"method": m, "result": {}, "error_code": 0} for m in methods]
    send_mock = mocker.patch.object(
        dummy_protocol._transport,
        "send",
        return_value={"result": {"responses": responses}, "error_code": 0},
    )

    await dummy_protocol.query(dict.fromkeys([*methods, "scanApList"]), retry_count=0)
    assert send_mock.call_count == 2
