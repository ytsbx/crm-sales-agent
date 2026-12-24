"""Stable read-only exit codes forwarded by crm-jst-client. Never expose upstream text."""
BUDGET_ERRORS = {
    "聚水潭调用预算已用完": 41,
    "聚水潭调用排队超时": 42,
    "聚水潭接口冷却中": 43,
    "聚水潭要求降低调用频率": 44,
}


def run(main):
    try:
        main()
    except Exception as exc:
        if type(exc).__name__ == "Busy":
            code = BUDGET_ERRORS.get(str(exc), 1)
        elif type(exc).__name__ == "JSTClientError":
            code = {"TIMEOUT": 45, "NETWORK": 45, "502": 46, "503": 46, "504": 46,
                    "429": 44}.get(str(exc.code), 48)
        elif isinstance(exc, ValueError):
            code = 47
        else:
            raise
        raise SystemExit(code) from None
