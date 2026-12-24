# -*- coding: utf-8 -*-
"""Decisões da compilação do GROMACS: versão, compilador e ferramentas (sem Qt, só biblioteca padrão).

Numa instalação nova do sistema, o que costuma falhar não é o GROMACS em si, mas a combinação:
- CUDA do apt (12.0) não aceita o GCC 13 do Ubuntu 24.04 / Mint 22;
- CUDA 13 (a que o winget instala) só compila o GROMACS 2025.3 ou mais novo;
- no Windows, o CMake/Ninja do Strawberry Perl entram no PATH antes dos corretos, o FFTW próprio não
  compila com o MSVC e o CUDA precisa ser apontado ao gerador do Visual Studio.
"""

import glob
import json
import os
import re
import shutil
import subprocess
from typing import List, Optional, Tuple

from BIN import platform_utils as pu

GROMACS_STABLE = "2024.5"      # CUDA 11.x/12.x (ou só CPU) no Linux
GROMACS_LATEST = "2026.4"      # CUDA 13 e Windows
CMAKE_MIN_LATEST = (3, 28)     # exigido pelo GROMACS 2026
_VS_GENERATORS = {16: "Visual Studio 16 2019", 17: "Visual Studio 17 2022"}

Version = Tuple[int, ...]


def version_tuple(text: str) -> Version:
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:3])


def _output(cmd: List[str]) -> str:
    kwargs: dict = {}
    if pu.IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60, **kwargs).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def cuda_version(nvcc: Optional[str]) -> Optional[Version]:
    m = re.search(r"release\s+(\d+)\.(\d+)", _output([nvcc, "--version"])) if nvcc else None
    return (int(m.group(1)), int(m.group(2))) if m else None


def default_version(cuda: Optional[Version], windows: bool) -> str:
    if cuda and cuda >= (13, 0):
        return GROMACS_LATEST
    if windows and (cuda is None or cuda >= (12, 1)):
        return GROMACS_LATEST
    return GROMACS_STABLE


def resolve_version(requested: str, cuda: Optional[Version]) -> Tuple[str, str]:
    """(versão a compilar, aviso). Só troca a versão pedida quando ela não compilaria com esse CUDA."""
    wanted = version_tuple(requested)
    if cuda and cuda >= (13, 0) and wanted < (2025, 3):
        return GROMACS_LATEST, (f"CUDA {cuda[0]}.{cuda[1]} needs GROMACS 2025.3 or newer: using {GROMACS_LATEST} "
                                f"instead of {requested}.")
    if cuda and cuda < (12, 1) and wanted >= (2025,):
        return GROMACS_STABLE, (f"GROMACS {requested} needs CUDA 12.1 or newer (found {cuda[0]}.{cuda[1]}): using "
                                f"{GROMACS_STABLE}.")
    return requested, ""


def max_gcc_for_cuda(cuda: Version) -> Optional[int]:
    """Maior versão principal do GCC aceita por esse CUDA (None = versão de CUDA desconhecida aqui)."""
    if cuda[0] == 11:
        return 11
    if cuda[0] == 12:
        if cuda[1] < 4:
            return 12
        return 13 if cuda[1] < 6 else 14
    return 15 if cuda[0] == 13 else None


def gcc_major(gcc: str = "gcc") -> Optional[int]:
    parts = version_tuple(_output([gcc, "-dumpversion"]))
    return parts[0] if parts else None


# ----------------------------------------------------------------------------- CMake
def cmake_version(cmake: Optional[str]) -> Version:
    return version_tuple(_output([cmake, "--version"]).partition("\n")[0]) if cmake else ()


def clean_path(path: str) -> str:
    """PATH sem o Strawberry Perl, cujo CMake, Ninja e GCC atrapalham a compilação com o Visual Studio."""
    return os.pathsep.join(p for p in path.split(os.pathsep) if "strawberry" not in p.lower())


def find_cmake_windows(min_version: Version, vs_path: str = "") -> Optional[str]:
    """CMake oficial, o do Visual Studio ou o do PATH (nunca o do Strawberry), na versão mínima."""
    candidates = [os.path.join(base, "CMake", "bin", "cmake.exe") for base in pu.program_dirs()]
    if vs_path:
        candidates.append(os.path.join(vs_path, "Common7", "IDE", "CommonExtensions", "Microsoft", "CMake", "CMake",
                                       "bin", "cmake.exe"))
    found = shutil.which("cmake", path=clean_path(os.environ.get("PATH", "")))
    if found:
        candidates.append(found)
    for candidate in candidates:
        if os.path.isfile(candidate) and cmake_version(candidate) >= min_version:
            return candidate
    return None


# ----------------------------------------------------------------------------- Visual Studio
def msvc_info() -> Optional[dict]:
    """Visual Studio 2019/2022 (ou Build Tools) com C++: {path, generator, cl}; None se não houver."""
    vswhere = os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                           "Microsoft Visual Studio", "Installer", "vswhere.exe")
    if not os.path.isfile(vswhere):
        return None
    out = _output([vswhere, "-latest", "-products", "*", "-version", "[16.0,18.0)", "-requires",
                   "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-format", "json", "-utf8"])
    try:
        entry = json.loads(out)[0]
        path = entry["installationPath"]
        generator = _VS_GENERATORS[version_tuple(entry["installationVersion"])[0]]
    except (ValueError, IndexError, KeyError, TypeError):
        return None
    compilers = glob.glob(os.path.join(glob.escape(path), "VC", "Tools", "MSVC", "*", "bin", "Hostx64", "x64",
                                       "cl.exe"))
    if not compilers:
        return None
    cl = max(compilers, key=lambda c: version_tuple(c.split("MSVC")[-1]))
    return {"path": path, "generator": generator, "cl": cl}


def windows_cmake_options(version: str, msvc: dict, prefix: str, nvcc: Optional[str]) -> List[str]:
    """Opções do `cmake` no Windows; `nvcc` None = só CPU. FFT pelo fftpack embutido (o FFTW próprio não
    compila no Windows); com CUDA, o PME na GPU usa o cuFFT."""
    opts = ["-G", msvc["generator"], "-A", "x64", f"-DCMAKE_GENERATOR_INSTANCE={msvc['path']}",
            f"-DCMAKE_INSTALL_PREFIX={prefix}", "-DREGRESSIONTEST_DOWNLOAD=OFF", "-DGMX_THREAD_MPI=ON",
            "-DGMX_OPENMP=ON", "-DBUILD_TESTING=OFF", "-DGMXAPI=OFF", "-DGMX_INSTALL_NBLIB_API=OFF",
            "-DGMX_FFT_LIBRARY=fftpack"]
    if not nvcc:
        return opts + ["-DGMX_GPU=OFF"]
    root = os.path.dirname(os.path.dirname(nvcc))
    host = "CMAKE_CUDA_HOST_COMPILER" if version_tuple(version) >= (2026,) else "CUDA_HOST_COMPILER"
    return ["-T", f"cuda={root}"] + opts + ["-DGMX_GPU=CUDA", f"-D{host}={msvc['cl'].replace(os.sep, '/')}"]
