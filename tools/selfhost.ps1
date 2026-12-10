<#
.SYNOPSIS
Build and exercise the self-hosted Verity driver without the Python seed.

.DESCRIPTION
`stage0/driver.c` is the C translation unit the Verity driver emits for
`src/driver/driver.vty`, so compiling it with a host C compiler produces the
driver the seed would have produced: the language builds itself with nothing
but a C compiler.

Tasks:

  build    compile `stage0/driver.c` into `build/verity[.exe]`, then check that
           the checked-in unit is current (default)
  verify   check that the checked-in unit is current, rebuilding first
  test     run the native programs in `tests/selfhost` and compare their output
           with the `.expected` files beside them
  clean    delete the build directory

`build` and `verify` are the same work seen from two sides -- the second only
says what the first assumes -- and `test` builds first as well, so every task
starts from a binary compiled out of the checked-in unit. Pass `-SkipVerify`
to compile without comparing.

A stale unit is a real failure: adding a construct to `src/driver/driver.vty`
and forgetting to re-emit `stage0/driver.c` would build a driver that does not
match its own source. Regenerate it with

    build/verity compile src/driver/driver.vty -o stage0/driver.c

.PARAMETER Task
The task to run; `build` when omitted.

.PARAMETER Compiler
A C compiler driver, as a name on `PATH` or a full path. Defaults to
`VERITY_CC`, then to the first of `cc`, `gcc`, `clang`, `tcc` or `zig` on
`PATH`, then to Visual Studio's `cl` inside its developer environment, located
through `VERITY_VSDEVCMD` or `vswhere` exactly as the seed's native backend
does.

.PARAMETER OutDirectory
Where build output goes; `build/` at the repository root when omitted.

.PARAMETER SkipVerify
Compile without comparing the built driver's output with `stage0/driver.c`.

.EXAMPLE
PS> ./tools/selfhost.ps1

Build the driver and confirm `stage0/driver.c` matches the source.

.EXAMPLE
PS> ./tools/selfhost.ps1 test -Compiler gcc

Build with gcc and run the native test programs.
#>
[CmdletBinding()]
param(
    [ValidateSet('build', 'verify', 'test', 'clean')]
    [string]$Task = 'build',

    [string]$Compiler = '',

    [string]$OutDirectory = '',

    [switch]$SkipVerify
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

#: Repository root: this script lives in ``<root>/tools``.
$root = Split-Path -Parent $PSScriptRoot

#: The checked-in stage-zero unit and the pieces it needs to build. The paths
#: are nested one part at a time because Windows PowerShell 5.1 only accepts two
#: arguments for `Join-Path`.
$unit = Join-Path (Join-Path $root 'stage0') 'driver.c'
$header = Join-Path (Join-Path $root 'src') 'runtime'
$source = Join-Path (Join-Path (Join-Path $root 'src') 'driver') 'driver.vty'
$cases = Join-Path (Join-Path $root 'tests') 'selfhost'

#: The driver's own source as the unit names it, relative to the repository
#: root: the checked-in unit is only reproducible through this exact path.
$relativeSource = 'src/driver/driver.vty'

if ($OutDirectory -eq '') {
    $OutDirectory = Join-Path $root 'build'
}
$build = [IO.Path]::GetFullPath($OutDirectory)
$executable = if ([IO.Path]::DirectorySeparatorChar -eq '\') { 'verity.exe' } else { 'verity' }


function Write-Status {
    param([string]$Message)

    Write-Host "selfhost: $Message"
}


function Find-Tool {
    <#
    .SYNOPSIS
    The absolute path of the application `Name`, or `$null` when it is absent.
    #>
    param([string]$Name)

    $command = Get-Command -Name $Name -CommandType Application -ErrorAction Ignore |
        Select-Object -First 1
    if ($null -eq $command) {
        return $null
    }
    return $command.Source
}


function Get-CompilerFamily {
    <#
    .SYNOPSIS
    The command-line family of the driver at `Path` (`msvc`, `tiny`, `zig` or
    `gnu`), which decides how the driver is invoked.
    #>
    param([string]$Path)

    $stem = [IO.Path]::GetFileNameWithoutExtension($Path).ToLowerInvariant()
    if ($stem -eq 'cl' -or $stem -eq 'clang-cl') {
        return 'msvc'
    }
    if ($stem -eq 'tcc') {
        return 'tiny'
    }
    if ($stem -eq 'zig') {
        return 'zig'
    }
    return 'gnu'
}



function Find-VsDevCmd {
    <#
    .SYNOPSIS
    The `VsDevCmd.bat` of the newest Visual Studio that ships the C++ tools, or
    `$null`. `VERITY_VSDEVCMD` wins, then `vswhere`, then the standard install
    roots -- the order the seed's native backend uses.
    #>
    $override = $env:VERITY_VSDEVCMD
    if ($override -and (Test-Path -LiteralPath $override)) {
        return (Resolve-Path -LiteralPath $override).Path
    }

    $roots = @()
    foreach ($name in @('ProgramFiles(x86)', 'ProgramFiles')) {
        $folder = [Environment]::GetEnvironmentVariable($name)
        if ($folder) {
            $roots += $folder
        }
    }
    if ($roots.Count -eq 0) {
        return $null
    }

    $vswhere = Join-Path $roots[0] 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (Test-Path -LiteralPath $vswhere) {
        $install = & $vswhere -latest -products '*' `
            -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
            -property installationPath
        if ($LASTEXITCODE -eq 0 -and $install) {
            $newest = ([string]($install | Select-Object -First 1)).Trim()
            $found = Join-Path $newest 'Common7\Tools\VsDevCmd.bat'
            if (Test-Path -LiteralPath $found) {
                return $found
            }
        }
    }

    foreach ($folder in $roots) {
        foreach ($year in @('2022', '2019', '2017')) {
            foreach ($edition in @('Enterprise', 'Professional', 'Community', 'BuildTools')) {
                $found = Join-Path $folder `
                    "Microsoft Visual Studio\$year\$edition\Common7\Tools\VsDevCmd.bat"
                if (Test-Path -LiteralPath $found) {
                    return $found
                }
            }
        }
    }
    return $null
}


function Resolve-Compiler {
    <#
    .SYNOPSIS
    A hashtable describing the C compiler to use, or `$null` when the host has
    none. The keys are always present: `Name`, `Family`, `Path` and `DevCmd`.
    #>
    param([string]$Requested)

    $wanted = $Requested
    if ($wanted -eq '' -and $env:VERITY_CC) {
        $wanted = $env:VERITY_CC
    }
    if ($wanted -and $wanted.Trim() -ne '') {
        $wanted = $wanted.Trim()
        $resolved = $null
        if (Test-Path -LiteralPath $wanted) {
            $resolved = (Resolve-Path -LiteralPath $wanted).Path
        }
        else {
            $resolved = Find-Tool -Name $wanted
        }
        if ($null -eq $resolved) {
            throw "cannot find C compiler '$wanted'"
        }
        return @{
            Name   = [IO.Path]::GetFileNameWithoutExtension($resolved)
            Family = Get-CompilerFamily -Path $resolved
            Path   = $resolved
            DevCmd = $null
        }
    }

    foreach ($candidate in @('cc', 'gcc', 'clang', 'tcc', 'zig')) {
        $resolved = Find-Tool -Name $candidate
        if ($null -ne $resolved) {
            return @{
                Name   = $candidate
                Family = Get-CompilerFamily -Path $resolved
                Path   = $resolved
                DevCmd = $null
            }
        }
    }

    # `cl.exe` is not on `PATH`; it lives inside the developer environment.
    $script = Find-VsDevCmd
    if ($null -ne $script) {
        return @{ Name = 'cl'; Family = 'msvc'; Path = $null; DevCmd = $script }
    }
    return $null
}


function Format-Compiler {
    <#
    .SYNOPSIS
    A one-line description of `Toolchain`, as it is reported to the user.
    #>
    param([hashtable]$Toolchain)

    if ($null -ne $Toolchain.Path) {
        return "$($Toolchain.Name) ($($Toolchain.Path))"
    }
    return "$($Toolchain.Name) (developer prompt)"
}


function Invoke-CCompiler {
    <#
    .SYNOPSIS
    Compile `Source` into `Output` with `Toolchain`, throwing when it fails.

    .DESCRIPTION
    The command line follows the compiler family: GNU-style drivers take
    `-std=c11`, `tcc` has no `-std`, `zig` reaches its C front end through
    `zig cc`, and `cl` has to be reached through a batch file that enters the
    developer environment first. MSVC also gets `_CRT_SECURE_NO_WARNINGS`,
    because the runtime header calls the portable C functions that MSVC marks
    deprecated.
    #>
    param(
        [hashtable]$Toolchain,
        [string]$Source,
        [string]$Output
    )

    if ($Toolchain.Family -eq 'msvc') {
        $object = [IO.Path]::ChangeExtension($Output, '.obj')
        $lines = @('@echo off', 'setlocal')
        if ($null -ne $Toolchain.DevCmd) {
            $lines += "call `"$($Toolchain.DevCmd)`" -arch=amd64 -host_arch=amd64 >nul"
            $lines += 'if errorlevel 1 exit /b 1'
        }
        $arguments = @(
            'cl', '/nologo', '/std:c11', '/W3', '/O2', '/D_CRT_SECURE_NO_WARNINGS',
            "/I`"$header`"", "`"$Source`"", "/Fe:`"$Output`"", "/Fo:`"$object`""
        )
        $lines += ($arguments -join ' ')
        $batch = Join-Path $build 'cc.bat'
        [IO.File]::WriteAllText($batch, (($lines -join "`r`n") + "`r`n"), [Text.Encoding]::ASCII)
        & cmd.exe /c $batch | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw "cl failed with exit code $LASTEXITCODE"
        }
        return
    }

    $prefix = @()
    $arguments = @()
    switch ($Toolchain.Family) {
        'zig' { $prefix = @('cc', '-std=c11', '-O2') }
        'tiny' { $prefix = @() }
        default { $prefix = @('-std=c11', '-O2') }
    }
    $arguments = $prefix + @("-I$header", '-o', $Output, $Source)
    & $Toolchain.Path @arguments | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "$($Toolchain.Name) failed with exit code $LASTEXITCODE"
    }
}


function Invoke-Build {
    <#
    .SYNOPSIS
    Compile the stage-zero unit into the build directory and answer its path.
    #>
    param([hashtable]$Toolchain)

    if (-not (Test-Path -LiteralPath $build)) {
        New-Item -ItemType Directory -Force -Path $build | Out-Null
    }
    $program = Join-Path $build $executable
    Write-Status ("building {0} with {1}" -f $executable, (Format-Compiler -Toolchain $Toolchain))
    Invoke-CCompiler -Toolchain $Toolchain -Source $unit -Output $program
    if (-not (Test-Path -LiteralPath $program)) {
        throw "the compiler reported success but produced no $executable"
    }
    return $program
}


function Test-StageZeroUnit {
    <#
    .SYNOPSIS
    Re-emit the driver's own unit and compare it with `stage0/driver.c`.
    #>
    param([string]$Program)

    $regenerated = Join-Path $build 'driver.regen.c'
    # The banner records the path the driver was given, so the comparison only
    # holds when the driver runs from the repository root on the same relative
    # source path the checked-in unit was emitted from.
    Push-Location $root
    try {
        & $Program compile $relativeSource -o $regenerated | Out-Host
    }
    finally {
        Pop-Location
    }
    if ($LASTEXITCODE -ne 0) {
        throw "the built driver could not lower $relativeSource (exit code $LASTEXITCODE)"
    }

    $stored = (Get-FileHash -LiteralPath $unit -Algorithm SHA256).Hash.ToLowerInvariant()
    $emitted = (Get-FileHash -LiteralPath $regenerated -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($stored -ne $emitted) {
        throw @"
stage0/driver.c is stale: the built driver emits a different unit.
  stage0/driver.c          $stored
  $regenerated  $emitted
Regenerate the checked-in unit from the same path the build uses:
  $executable compile src/driver/driver.vty -o stage0/driver.c
"@
    }
    Write-Status "stage0/driver.c is current (sha256 $stored)"
}



function Invoke-NativeTests {
    <#
    .SYNOPSIS
    Check, lower, build and run every case in `tests/selfhost`; answer the
    number of failures.

    .DESCRIPTION
    Each case is a `.vty` module beside a `.expected` file with the exact
    standard output it prints. Comparing text rather than exit status is what
    makes the cases worth keeping: a driver that miscompiles a loop still exits
    zero. Line endings are normalised first, because a C `stdout` in text mode
    turns each `\n` into `\r\n` on Windows.
    #>
    param(
        [hashtable]$Toolchain,
        [string]$Program
    )

    $found = @(Get-ChildItem -LiteralPath $cases -Filter '*.vty' | Sort-Object Name)
    if ($found.Count -eq 0) {
        throw "no cases in $cases"
    }
    $output = Join-Path $build 'selfhost'
    New-Item -ItemType Directory -Force -Path $output | Out-Null
    $failures = 0

    foreach ($case in $found) {
        $name = $case.BaseName
        $expected = Join-Path $case.DirectoryName "$name.expected"
        if (-not (Test-Path -LiteralPath $expected)) {
            Write-Host "FAIL $name (no $name.expected beside it)"
            $failures = $failures + 1
            continue
        }

        & $Program check $case.FullName | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Host "FAIL $name (check reported diagnostics)"
            $failures = $failures + 1
            continue
        }

        $unitFile = Join-Path $output "$name.c"
        & $Program compile $case.FullName -o $unitFile | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Host "FAIL $name (compile failed)"
            $failures = $failures + 1
            continue
        }

        $binary = Join-Path $output "$name$([IO.Path]::GetExtension($executable))"
        try {
            Invoke-CCompiler -Toolchain $Toolchain -Source $unitFile -Output $binary
        }
        catch {
            Write-Host "FAIL $name ($($_.Exception.Message))"
            $failures = $failures + 1
            continue
        }

        $observed = Join-Path $output "$name.out"
        & cmd.exe /c "`"$binary`" > `"$observed`""
        if ($LASTEXITCODE -ne 0) {
            Write-Host "FAIL $name (exited with $LASTEXITCODE)"
            $failures = $failures + 1
            continue
        }

        $want = ([IO.File]::ReadAllText($expected)).Replace("`r`n", "`n")
        $got = ([IO.File]::ReadAllText($observed)).Replace("`r`n", "`n")
        if ($want -ceq $got) {
            Write-Host "ok   $name"
            continue
        }

        $failures = $failures + 1
        Write-Host "FAIL $name (output differs)"
        $wantLines = $want.Split("`n")
        $gotLines = $got.Split("`n")
        $count = [Math]::Max($wantLines.Count, $gotLines.Count)
        $index = 0
        while ($index -lt $count) {
            $expectedLine = if ($index -lt $wantLines.Count) { $wantLines[$index] } else { '<nothing>' }
            $observedLine = if ($index -lt $gotLines.Count) { $gotLines[$index] } else { '<nothing>' }
            if ($expectedLine -cne $observedLine) {
                Write-Host "     line $($index + 1): expected [$expectedLine], got [$observedLine]"
                break
            }
            $index = $index + 1
        }
    }
    return $failures
}


# ---------------------------------------------------------------------------
# The tasks
# ---------------------------------------------------------------------------

if ($Task -eq 'clean') {
    if (Test-Path -LiteralPath $build) {
        Remove-Item -LiteralPath $build -Recurse -Force
        Write-Status "removed $build"
    }
    else {
        Write-Status "nothing to remove; $build does not exist"
    }
    exit 0
}

try {
    $toolchain = Resolve-Compiler -Requested $Compiler
    if ($null -eq $toolchain) {
        throw @"
no C compiler found.
Install gcc, clang, tcc or zig, install the Visual Studio C++ build tools, or
point VERITY_CC at a driver (and VERITY_VSDEVCMD at VsDevCmd.bat for cl).
"@
    }
    Write-Status ("using " + (Format-Compiler -Toolchain $toolchain))

    $program = Invoke-Build -Toolchain $toolchain
    Write-Status "wrote $program"

    if (-not $SkipVerify) {
        Test-StageZeroUnit -Program $program
    }

    if ($Task -eq 'test') {
        $failures = Invoke-NativeTests -Toolchain $toolchain -Program $program
        $total = @(Get-ChildItem -LiteralPath $cases -Filter '*.vty').Count
        if ($failures -gt 0) {
            Write-Status "$failures of $total native cases failed"
            exit 1
        }
        Write-Status "$total native cases passed"
    }
}
catch {
    Write-Host "selfhost: $($_.Exception.Message)"
    exit 1
}

