from datetime import datetime, timedelta, timezone

import pytest

from a1hunter import capacity as cap
from a1hunter.capacity import Expected, Kind, M

TEN = "ocid1.tenancy.oc1..aaaa"
AD = "Uocm:AP-MUMBAI-1-AD-1"
EXP = Expected(TEN, AD, "VM.Standard.A1.Flex", 2, 12)
NOW = 1_800_000_000.0


def report(status="AVAILABLE", ocpus=2.0, mem=12.0, shape="VM.Standard.A1.Flex", ad=AD, comp=TEN,
           age=10, count=None, cfg=True, tc="auto", entries=1):
    tcv = datetime.fromtimestamp(NOW - age, tz=timezone.utc) if tc == "auto" else tc
    av = M.CapacityReportShapeAvailability(
        instance_shape=shape, availability_status=status, available_count=count,
        instance_shape_config=M.CapacityReportInstanceShapeConfig(ocpus=ocpus, memory_in_gbs=mem) if cfg else None)
    return M.ComputeCapacityReport(compartment_id=comp, availability_domain=ad,
                                   shape_availabilities=[av] * entries, time_created=tcv)


def ev(r, strict=True):
    return cap.evaluate(r, EXP, NOW, 120, strict)


def test_exact_available():
    v = ev(report())
    assert v.kind is Kind.AVAILABLE and v.launchable


def test_out_of_host_capacity():
    assert ev(report("OUT_OF_HOST_CAPACITY")).kind is Kind.OUT_OF_CAPACITY


def test_hardware_not_supported_is_not_available():
    v = ev(report("HARDWARE_NOT_SUPPORTED"))
    assert v.kind is Kind.UNSUPPORTED and not v.launchable


@pytest.mark.parametrize("raw", ["available", "Available ", "MAYBE", "", None])
def test_unknown_or_case_mangled_status_is_never_available(raw):
    v = ev(report(raw))
    assert v.kind is Kind.UNKNOWN_STATUS and not v.launchable


@pytest.mark.parametrize("kw", [dict(ocpus=4.0), dict(mem=24.0), dict(ocpus=1.0, mem=6.0)])
def test_available_for_other_ocpu_ram_is_rejected(kw):
    v = ev(report(**kw))
    assert v.kind is Kind.INVALID and not v.launchable


def test_other_shape_rejected():
    assert ev(report(shape="VM.Standard.E4.Flex")).kind is Kind.INVALID


def test_other_availability_domain_rejected():
    assert ev(report(ad="Uocm:AP-MUMBAI-1-AD-2")).kind is Kind.INVALID


def test_wrong_compartment_echo_rejected():
    assert ev(report(comp="ocid1.compartment.oc1..child")).kind is Kind.INVALID


def test_stale_report_rejected():
    v = ev(report(age=500))
    assert v.kind is Kind.STALE and not v.launchable


def test_future_report_rejected():
    assert ev(report(age=-500)).kind is Kind.INVALID


@pytest.mark.parametrize("tc", [None, "yesterday", datetime(2027, 1, 1)])   # missing / not a timestamp / naive
def test_missing_or_ambiguous_timestamp_rejected(tc):
    assert ev(report(tc=tc)).kind is Kind.INVALID


@pytest.mark.parametrize("entries", [0, 2])
def test_wrong_number_of_entries_rejected(entries):
    assert ev(report(entries=entries)).kind is Kind.INVALID


def test_missing_config_echo_rejected_when_strict_but_allowed_when_relaxed():
    assert ev(report(cfg=False)).kind is Kind.INVALID
    assert ev(report(cfg=False), strict=False).kind is Kind.AVAILABLE


def test_none_report_rejected():
    assert ev(None).kind is Kind.INVALID


@pytest.mark.parametrize("count", [None, 0, 5])
def test_available_count_is_informational_only(count):
    # Not provided to ordinary tenancies: absence/zero must neither prove nor disprove capacity.
    assert ev(report("AVAILABLE", count=count)).kind is Kind.AVAILABLE
    assert ev(report("OUT_OF_HOST_CAPACITY", count=count)).kind is Kind.OUT_OF_CAPACITY


def test_request_uses_root_compartment_and_exact_config():
    d = cap.build_request(EXP)
    assert d.compartment_id == TEN and d.availability_domain == AD
    (sa,) = d.shape_availabilities
    assert (sa.instance_shape, sa.instance_shape_config.ocpus, sa.instance_shape_config.memory_in_gbs) == (
        "VM.Standard.A1.Flex", 2.0, 12.0)


def test_reference_time_prefers_server_date_header():
    t = cap.reference_time({"Date": "Wed, 21 Oct 2026 07:28:00 GMT"}, fallback=1.0)
    assert t == pytest.approx(1792567680.0)
    assert cap.reference_time({}, fallback=42.0) == 42.0


# The SDK model silently rewrites unknown enum strings to 'UNKNOWN_ENUM_VALUE' (see the two tests above), so to prove OUR
# exact-match logic we must feed the evaluator raw objects that bypass the model.
from types import SimpleNamespace as NS


def raw_report(status):
    av = NS(instance_shape="VM.Standard.A1.Flex", availability_status=status, available_count=None,
            instance_shape_config=NS(ocpus=2.0, memory_in_gbs=12.0))
    return NS(time_created=datetime.fromtimestamp(NOW - 5, tz=timezone.utc), compartment_id=TEN,
              availability_domain=AD, shape_availabilities=[av])


@pytest.mark.parametrize("raw", ["available", "Available ", " AVAILABLE", "AVAILABLE\n", "MAYBE", "", None, 1, True])
def test_only_the_exact_string_AVAILABLE_counts_even_without_sdk_normalisation(raw):
    assert ev(raw_report(raw)).kind is Kind.UNKNOWN_STATUS


def test_sdk_maps_unknown_status_to_unknown_enum_value_and_we_pause_on_it():
    v = ev(report("BRAND_NEW_STATUS"))
    assert v.kind is Kind.UNKNOWN_STATUS and v.status_raw == "UNKNOWN_ENUM_VALUE"
