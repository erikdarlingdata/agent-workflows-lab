<#
Runs install_missed_run_alarm.sql through sqlcmd. With a proxy, this is the way to install it.

    powershell -NoProfile -ExecutionPolicy Bypass -File install_missed_run_alarm.ps1 `
        -Server <server> `
        -PythonPath "C:\Program Files\Python312\python.exe" `
        -AlarmFolder "C:\ProgramData\AlarmHost" `
        -ProxyAccount "none"

Run it as a member of sysadmin (it connects with Windows authentication). The parameters are the
values of the same names in the script: PythonPath is python_path, AlarmFolder is alarm_folder
and ProxyAccount is proxy_account, a Windows account, the word none, or the word remove.

Why it exists: the install script cannot check that the password of the proxy account is set
(a check in the script would put the password in the text of its own statement, where an
Extended Events session that records batch text holds it). A password that is empty, or not set
at all, would reach the credential, the install would report success, and every run of the job
would fail at the proxy logon. So this wrapper is the check, and it runs before sqlcmd does.

With a proxy account, it takes the password from the environment variable proxy_password, or asks
for it with the input hidden. It stops with exit code 1 when the answer is empty, or when it holds
a single quote, which the credential batch cannot take. It gives the password to sqlcmd through the
environment of the sqlcmd process only, never on the command line, and never prints or logs it. When
it put the variable there itself, it takes it out again, or puts back the value that was there
before, when sqlcmd ends. With none or remove it needs no password: it defines the variable as the
text not-used for sqlcmd, because the ODBC sqlcmd stops on a variable that is not defined even when the
batch that holds it does not run, and the Go sqlcmd (v1.9.0) leaves the name of an undefined variable in
the text. That text is never a secret, because the credential batch does not run with none or remove.

It passes -b to sqlcmd, and exits with the exit code of sqlcmd.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Server,

    [Parameter(Mandatory = $true)]
    [string]$PythonPath,

    [Parameter(Mandatory = $true)]
    [string]$AlarmFolder,

    [Parameter(Mandatory = $true)]
    [string]$ProxyAccount,

    [string]$Database = 'AgentWorkflowsLab'
)

$ErrorActionPreference = 'Stop'

function Stop-Install {
    param([string]$Message)
    [Console]::Error.WriteLine($Message)
    exit 1
}

if ($null -eq (Get-Command -Name sqlcmd -CommandType Application -ErrorAction SilentlyContinue)) {
    Stop-Install 'sqlcmd is not on the PATH. Install it, or open a window where it is.'
}

$password = $null
$needsPassword = ($ProxyAccount -ne 'none') -and ($ProxyAccount -ne 'remove')

if ($needsPassword) {
    $password = $env:proxy_password
    if ([string]::IsNullOrEmpty($password)) {
        try {
            $secure = Read-Host -Prompt "Password of $ProxyAccount" -AsSecureString
            $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
            try {
                $password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
            }
            finally {
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
            }
        }
        catch {
            # No console to ask on, or no answer: the same refusal as an empty one.
            $password = $null
        }
    }

    if ([string]::IsNullOrEmpty($password)) {
        Stop-Install 'The password of the proxy account is empty, so nothing was installed. Set proxy_password, or run again and type it when asked.'
    }

    if ($password.Contains("'")) {
        Stop-Install 'The password of the proxy account holds a single quote, which the install script cannot take, so nothing was installed.'
    }
}

# Windows PowerShell 5.1 puts a value with a space in double quotes and leaves a trailing backslash as it is, so
# "alarm_folder=C:\Alarm Host\" ends in \" and sqlcmd reads the quote as part of the value, glued to the next
# argument (proxy_account then goes missing). The script adds its own backslash after the folder, so none is lost.
$AlarmFolder = $AlarmFolder.TrimEnd('\')

$sqlFile = Join-Path -Path $PSScriptRoot -ChildPath 'install_missed_run_alarm.sql'
$before = $env:proxy_password
$exitCode = 1

try {
    if ($needsPassword) {
        $env:proxy_password = $password
    }
    else {
        # The batch with CREATE CREDENTIAL does not run with none or remove, but a sqlcmd that stops on a
        # variable that is not defined (the ODBC one) still wants the name defined. This text is no secret.
        $env:proxy_password = 'not-used'
    }

    & sqlcmd -S $Server -d $Database -E -b -i $sqlFile -v "python_path=$PythonPath" "alarm_folder=$AlarmFolder" "proxy_account=$ProxyAccount"
    $exitCode = $LASTEXITCODE
}
finally {
    if ([string]::IsNullOrEmpty($before)) {
        Remove-Item -Path Env:\proxy_password -ErrorAction SilentlyContinue
    }
    else {
        $env:proxy_password = $before
    }
    $password = $null
}

exit $exitCode
