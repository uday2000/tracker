# Windows portable bundle

The Windows bundle is a self-contained **CLI executable** built on a Windows runner. It
includes the Python runtime, Python dependencies, and the compiled browser frontend.
It does not require Python, Node.js, uv, pnpm, or Docker on the target machine.

## Build

The GitHub Actions workflow builds the bundle and uploads it as a workflow artifact.
The bundle is currently a portable application directory, not an installer. Extract
the ZIP to a user-writable location and run `Chavanni.exe` from PowerShell.

## First run

Use PowerShell in the extracted directory:

```powershell
.\Chavanni.exe migrate --yes
.\Chavanni.exe auth bootstrap
.\Chavanni.exe web --host 127.0.0.1 --port 8765
```

Open http://localhost:8765 and complete passkey registration with the one-time
bootstrap token printed by the second command. Save the recovery key.

For localhost HTTP, set the cookie option in that PowerShell session before starting
the server:

```powershell
$env:CHAVANNI_COOKIE_SECURE = "0"
.\Chavanni.exe web --host 127.0.0.1 --port 8765
```

Subsequent launches only need the cookie setting and the `web` command. The database
and configuration remain in the normal Windows user-profile locations, not beside
the executable. Keep the extracted application directory intact while running it.

This is an initial packaging target. A signed installer and a friendlier desktop
launcher (automatic startup, browser launch, first-run bootstrap handoff, and clean
shutdown) are follow-up work; do not treat this artifact as a polished installer.
