// Run under Wine with make test-hid. Mock the HID parser so no hardware is needed.
#include "../plugins/hid/hid.cpp"
#include <cassert>

static NTSTATUS result = HIDP_STATUS_SUCCESS;
static unsigned queries;

extern "C" NTSTATUS NTAPI HidP_SetUsageValue(HIDP_REPORT_TYPE, USAGE, USHORT, USAGE, ULONG,
    PHIDP_PREPARSED_DATA, PCHAR, ULONG)
{
    return result;
}

extern "C" NTSTATUS NTAPI HidP_SetUsages(HIDP_REPORT_TYPE, USAGE, USHORT, PUSAGE, PULONG,
    PHIDP_PREPARSED_DATA, PCHAR report, ULONG)
{
    report[1] = 1;
    return result;
}

extern "C" NTSTATUS NTAPI HidP_UnsetUsages(HIDP_REPORT_TYPE, USAGE, USHORT, PUSAGE, PULONG count,
    PHIDP_PREPARSED_DATA, PCHAR report, ULONG)
{
    report[1] = 0;
    *count = 0;
    return result;
}

extern "C" NTSTATUS NTAPI HidP_GetSpecificValueCaps(HIDP_REPORT_TYPE, USAGE, USHORT, USAGE usage,
    PHIDP_VALUE_CAPS caps, PUSHORT count, PHIDP_PREPARSED_DATA)
{
    ++queries;
    caps->ReportID = 2;
    *count = 1;
    return usage == 7 ? HIDP_STATUS_SUCCESS : HIDP_STATUS_USAGE_NOT_FOUND;
}

extern "C" NTSTATUS NTAPI HidP_GetSpecificButtonCaps(HIDP_REPORT_TYPE, USAGE, USHORT, USAGE usage,
    PHIDP_BUTTON_CAPS caps, PUSHORT count, PHIDP_PREPARSED_DATA)
{
    ++queries;
    assert(usage == 7);
    caps->ReportID = 3;
    *count = 1;
    return HIDP_STATUS_SUCCESS;
}

int main()
{
    char report[2] = {};
    auto set = [&](HIDP_REPORT_TYPE type, USAGE usage = 7) {
        return proxy_SetUsageValue(type, 8, 0, usage, 1, nullptr, report, sizeof(report));
    };
    assert(set(HidP_Output) == result && report[0] == 2);
    report[0] = 5;
    assert(set(HidP_Output) == result && report[0] == 5);
    report[0] = 0;
    assert(set(HidP_Input) == result && !report[0]);
    result = HIDP_STATUS_USAGE_NOT_FOUND;
    assert(set(HidP_Output) == result && !report[0] && queries == 1);
    result = HIDP_STATUS_SUCCESS;
    assert(set(HidP_Output, 9) == result && !report[0] && queries == 2);

    USAGE usage = 7;
    ULONG count = 1;
    assert(proxy_SetUsages(HidP_Output, 8, 0, &usage, &count, nullptr, report, 2) == result);
    assert(report[0] == 3 && report[1] == 1);
    report[0] = 0;
    assert(proxy_UnsetUsages(HidP_Output, 8, 0, &usage, &count, nullptr, report, 2) == result);
    assert(report[0] == 3 && !report[1]);
    report[0] = 0;
    assert(proxy_SetUsages(HidP_Output, 8, 0, nullptr, &count, nullptr, report, 2) == result);
    assert(!report[0] && queries == 4);
}
