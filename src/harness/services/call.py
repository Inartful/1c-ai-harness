"""Implementation of `harness call`: invoke an exported function of a 1C module via COMConnector.

Arguments go in as JSON (objects become `Структура`, arrays `Массив`, ISO dates `Дата`).
The result comes back as JSON: structures/maps as objects, arrays as lists, value tables as
`{"columns", "rows"}`, spreadsheet documents as files saved next to the caller (the bytes travel
inside the JSON, so the same path works over SSH without scp).
"""

import base64
import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from harness.errors import ConfigError
from harness.services.query import PS_CONNECT, powershell_argv, resolve_connection
from harness.system.runner import CommandRunner, clean_powershell_error, run

_CALL_TIMEOUT_S = 900.0
FORMATS = ("xlsx", "txt", "html", "pdf", "mxl", "docx", "ods")

_PS_CALL = PS_CONNECT + r"""
$gp = [Reflection.BindingFlags]::GetProperty
$im = [Reflection.BindingFlags]::InvokeMethod
# Arguments passed through a PowerShell parameter come back wrapped in PSObject; a wrapped COM
# value reaches 1C as garbage (e.g. Записать silently writes nothing), so unwrap them.
function Inv($o, $n, $a) {
    $plain = $null
    if ($null -ne $a) {
        $plain = [object[]]::new($a.Count)
        for ($i = 0; $i -lt $a.Count; $i++) {
            if ($null -ne $a[$i]) { $plain[$i] = $a[$i].psobject.BaseObject }
        }
    }
    , $o.GetType().InvokeMember($n, $im, $null, $o, $plain)
}
function GetP($o, $n) { , $o.GetType().InvokeMember($n, $gp, $null, $o, $null) }
function Fail($prefix, $err) {
    $e = $err.Exception
    while ($e.InnerException) { $e = $e.InnerException }
    [Console]::Error.WriteLine($prefix + $e.Message)
    exit 3
}
$iso = '^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?$'

function To1C($v) {
    if ($null -eq $v) { return $null }
    if ($v -is [datetime]) { return $v }
    if ($v -is [string]) {
        if ($v -match $iso) {
            return [datetime]::Parse($v, [Globalization.CultureInfo]::InvariantCulture)
        }
        return $v
    }
    if ($v -is [bool] -or $v -is [int] -or $v -is [long] -or $v -is [double] -or $v -is [decimal]) {
        return $v
    }
    if ($v -is [System.Array]) {
        $arr = $conn.NewObject("Массив")
        foreach ($x in $v) { Inv $arr "Добавить" @(, (To1C $x)) | Out-Null }
        return , $arr
    }
    $s = $conn.NewObject("Структура")
    foreach ($p in $v.PSObject.Properties) {
        Inv $s "Вставить" @($p.Name, (To1C $p.Value)) | Out-Null
    }
    return , $s
}

function Has($o, $name) {
    try { $null = $o.GetType().InvokeMember($name, $gp, $null, $o, $null); return $true }
    catch { return $false }
}
function Can($o, $name) {
    try { $null = $o.GetType().InvokeMember($name, $im, $null, $o, $null); return $true }
    catch { return $false }
}

function From1C($v, $depth) {
    if ($null -eq $v) { return $null }
    if ($v -is [string] -or $v -is [bool] -or $v -is [int] -or $v -is [long] -or
        $v -is [double] -or $v -is [decimal]) { return $v }
    if ($v -is [datetime]) { return $v.ToString("s") }
    if ($depth -gt 8) { return $conn.String($v) }
    # ТипЗнч is not reachable through COM: recognise values by their members.
    if (Has $v "ВысотаТаблицы") {
        $name = "harness-call-" + [guid]::NewGuid().ToString() + "." + $cfg.ext
        $tmp = Join-Path $env:TEMP $name
        $kind = GetP (GetP $conn "ТипФайлаТабличногоДокумента") $cfg.format
        Inv $v "Записать" @($tmp, $kind) | Out-Null
        # 1C writes no file at all for an empty spreadsheet.
        if (-not (Test-Path $tmp)) { return "<empty spreadsheet>" }
        $bytes = [IO.File]::ReadAllBytes($tmp)
        Remove-Item $tmp -Force
        return [ordered]@{ '$file' = [Convert]::ToBase64String($bytes); ext = $cfg.ext }
    }
    if ((Has $v "Колонки") -and -not (Has $v "Строки")) {
        $colsObj = GetP $v "Колонки"
        $n = Inv $colsObj "Количество" $null
        $cols = @()
        for ($i = 0; $i -lt $n; $i++) {
            $cols += [string](GetP (Inv $colsObj "Получить" @($i)) "Имя")
        }
        $rows = @()
        $count = 0
        foreach ($r in $v) {
            if ($count -ge $cfg.maxRows) { break }
            $row = [ordered]@{}
            for ($i = 0; $i -lt $n; $i++) {
                $row[$cols[$i]] = From1C (Inv $r "Получить" @($i)) ($depth + 1)
            }
            $rows += [pscustomobject]$row
            $count++
        }
        return [ordered]@{ columns = $cols; rows = $rows; total = (Inv $v "Количество" $null) }
    }
    if (Can $v "ВГраница") {
        $list = @()
        foreach ($x in $v) { $list += , (From1C $x ($depth + 1)) }
        return , $list
    }
    if (Can $v "Количество") {
        $o = [ordered]@{}
        $isMap = $true
        foreach ($kv in $v) {
            if (-not (Has $kv "Ключ")) { $isMap = $false; break }
            $o[$conn.String((GetP $kv "Ключ"))] = From1C (GetP $kv "Значение") ($depth + 1)
        }
        if ($isMap) { return $o }
    }
    return $conn.String($v)
}

try {
    $target = $conn
    foreach ($part in $cfg.path) { $target = GetP $target $part }
    $argList = [object[]]::new($cfg.args.Count)
    for ($i = 0; $i -lt $cfg.args.Count; $i++) { $argList[$i] = To1C $cfg.args[$i] }
    $res = $target.GetType().InvokeMember($cfg.function, $im, $null, $target, $argList)
} catch { Fail "1C_CALL_ERROR: " $_ }
try {
    $out = From1C $res 0
} catch { Fail "1C_RESULT_ERROR: " $_ }
[pscustomobject]@{ result = $out } | ConvertTo-Json -Depth 30 -Compress
"""


class CallResult(BaseModel):
    """Structured result of `harness call`."""

    result: object = None
    files: list[Path] = Field(default_factory=list)
    seconds: float = 0.0


# The call script is longer than the remote cmd.exe line limit (8191 chars), so only this
# loader goes into `-EncodedCommand`; stdin carries the config line, then the script (Base64).
_PS_LOADER = r"""
$lines = [Console]::In.ReadToEnd().Split([char]10)
$cfgB64 = $lines[0].Trim()
Invoke-Expression ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($lines[1].Trim())))
"""


def _encoded_loader() -> str:
    return base64.b64encode(_PS_LOADER.encode("utf-16-le")).decode("ascii")


def _script_b64() -> str:
    return base64.b64encode(_PS_CALL.encode("utf-8")).decode("ascii")


def _save_files(value: object, out_dir: Path, name: str, files: list[Path]) -> object:
    """Replace `{"$file": base64}` nodes with saved file paths (named by their JSON path)."""
    if isinstance(value, dict):
        if "$file" in value:
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / f"{name or 'result'}.{value.get('ext', 'bin')}"
            target.write_bytes(base64.b64decode(str(value["$file"])))
            files.append(target)
            return str(target)
        return {
            key: _save_files(item, out_dir, _join(name, key), files) for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _save_files(item, out_dir, _join(name, str(i)), files) for i, item in enumerate(value)
        ]
    return value


def _join(prefix: str, key: str) -> str:
    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", key)
    return f"{prefix}_{safe}" if prefix else safe


def run_call(
    target: str,
    args: list[object],
    *,
    out_dir: Path,
    fmt: str = "xlsx",
    max_rows: int = 500,
    server: str | None = None,
    ref: str | None = None,
    file_path: Path | None = None,
    usr: str | None = None,
    pwd: str | None = None,
    ssh: str | None = None,
    runner: CommandRunner = run,
) -> CallResult:
    """Call `Module.Function` (or a deeper path) in an infobase via `V83.COMConnector`.

    Args:
        target: Dotted path from the global context, e.g. `МойМодуль.СформироватьОтчет`
            or `Справочники.Валюты.НайтиПоКоду` (the last part is the method).
        args: Positional arguments as JSON values.
        out_dir: Where spreadsheet documents from the result are saved.
        fmt: Spreadsheet file format (see `FORMATS`).
        max_rows: Row limit per value table in the result.
        server: 1C cluster server (`Srvr`).
        ref: Infobase name (`Ref`).
        file_path: File infobase directory (`File`).
        usr: 1C user name (falls back to `ONEC_USR`).
        pwd: 1C password (falls back to `ONEC_PWD`).
        ssh: SSH target (falls back to `ONEC_SSH` for cluster bases only).
        runner: Command runner, injectable for tests.

    Returns:
        The converted result, saved files and elapsed seconds.

    Raises:
        ConfigError: On bad parameters, a 1C error or unparsable output.
    """
    if file_path is None and (not server or not ref):
        msg = "provide either --ib or both --server and --ref"
        raise ConfigError(msg)
    parts = [part for part in target.split(".") if part]
    if len(parts) < 2:
        msg = f"target must be Module.Function, got {target!r}"
        raise ConfigError(msg)
    if fmt not in FORMATS:
        msg = f"unknown format {fmt!r}; use one of {', '.join(FORMATS)}"
        raise ConfigError(msg)
    resolved_usr, resolved_pwd, resolved_ssh = resolve_connection(file_path, usr, pwd, ssh)
    payload = {
        "server": server or "",
        "ref": ref or "",
        "file": str(file_path.resolve()) if file_path is not None else "",
        "usr": resolved_usr or "",
        "pwd": resolved_pwd or "",
        "path": parts[:-1],
        "function": parts[-1],
        "args": args,
        "format": fmt.upper(),
        "ext": fmt,
        "maxRows": max_rows,
    }
    config = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode()
    argv = powershell_argv(_encoded_loader(), resolved_ssh)
    stdin = f"{config}\n{_script_b64()}\n"
    result = runner(argv, timeout_s=_CALL_TIMEOUT_S, input_text=stdin, check=False)
    for marker in ("1C_CALL_ERROR: ", "1C_RESULT_ERROR: "):
        if marker in result.stderr:
            detail = result.stderr.split(marker, 1)[1].split("\n", 1)[0].strip()
            kind = "call" if "CALL" in marker else "result conversion"
            msg = f"1C {kind} error: {detail}"
            raise ConfigError(msg)
    if result.returncode != 0:
        detail = clean_powershell_error(result.stderr)[-2000:] or result.stderr.strip()[-2000:]
        msg = f"COMConnector script failed (code {result.returncode}): {detail}"
        raise ConfigError(msg)
    raw = result.stdout.strip()
    start = raw.find("{")
    try:
        data = json.loads(raw[start:] if start >= 0 else raw)
    except json.JSONDecodeError as exc:
        msg = f"invalid JSON from COMConnector: {exc}\noutput: {raw[:300]}"
        raise ConfigError(msg) from exc
    files: list[Path] = []
    value = _save_files(data.get("result"), out_dir, "", files)
    return CallResult(result=value, files=files, seconds=round(result.duration_s, 2))
