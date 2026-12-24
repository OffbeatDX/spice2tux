// Adapted from KurosakiHT/hidproxy (GPL-3.0). Wine can leave report[0] zero
// after setting a usage, so the controller rejects the entire lighting report.
#include <windows.h>
extern "C" {
#include <hidsdi.h>
}

extern "C" NTSTATUS NTAPI proxy_SetUsageValue(HIDP_REPORT_TYPE type, USAGE page, USHORT collection,
    USAGE usage, ULONG value, PHIDP_PREPARSED_DATA data, PCHAR report, ULONG length)
{
    auto status = HidP_SetUsageValue(type, page, collection, usage, value, data, report, length);
    if (status == HIDP_STATUS_SUCCESS && type == HidP_Output && length && !report[0]) {
        HIDP_VALUE_CAPS caps[16];
        USHORT count = 16;
        if (HidP_GetSpecificValueCaps(type, page, collection, usage, caps, &count, data)
                == HIDP_STATUS_SUCCESS && count)
            report[0] = static_cast<char>(caps[0].ReportID);
    }
    return status;
}

static NTSTATUS set_usages(decltype(&HidP_SetUsages) setter, HIDP_REPORT_TYPE type, USAGE page,
    USHORT collection, PUSAGE usages, PULONG count, PHIDP_PREPARSED_DATA data, PCHAR report, ULONG length)
{
    const bool requested = count && *count && usages;
    auto status = setter(type, page, collection, usages, count, data, report, length);
    if (status == HIDP_STATUS_SUCCESS && type == HidP_Output && requested && length && !report[0]) {
        HIDP_BUTTON_CAPS caps[16];
        USHORT size = 16;
        if (HidP_GetSpecificButtonCaps(type, page, collection, usages[0], caps, &size, data)
                == HIDP_STATUS_SUCCESS && size)
            report[0] = static_cast<char>(caps[0].ReportID);
    }
    return status;
}

extern "C" NTSTATUS NTAPI proxy_SetUsages(HIDP_REPORT_TYPE type, USAGE page, USHORT collection,
    PUSAGE usages, PULONG count, PHIDP_PREPARSED_DATA data, PCHAR report, ULONG length)
{
    return set_usages(HidP_SetUsages, type, page, collection, usages, count, data, report, length);
}

extern "C" NTSTATUS NTAPI proxy_UnsetUsages(HIDP_REPORT_TYPE type, USAGE page, USHORT collection,
    PUSAGE usages, PULONG count, PHIDP_PREPARSED_DATA data, PCHAR report, ULONG length)
{
    return set_usages(HidP_UnsetUsages, type, page, collection, usages, count, data, report, length);
}
