"""Transporte del agente SSH en Windows: un named pipe que solo abren el sistema y
el usuario que lo creo, que rechaza clientes remotos y que no deja levantar un
segundo agente con el mismo nombre. Cada conexion se atiende en su hilo; el
proceso que pide la firma se describe por su ejecutable y el de su padre.
"""

import _winapi
import ctypes
import threading
from ctypes import wintypes
from typing import Dict, Optional, Tuple

from .ssh_agente import Agente, atender, describir_proceso

_RECHAZAR_REMOTOS = 0x8
_BUFFER = 65536
_SDDL = "D:P(A;;GA;;;SY)(A;;GA;;;OW)"
_SNAPSHOT_PROCESOS = 0x2


class _AtributosSeguridad(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _EntradaProceso(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_EntradaProceso)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_EntradaProceso)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetNamedPipeClientProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    return kernel32


def _procesos() -> Dict[int, Tuple[int, str]]:
    kernel32 = _kernel32()
    foto = kernel32.CreateToolhelp32Snapshot(_SNAPSHOT_PROCESOS, 0)
    if not foto or foto == wintypes.HANDLE(-1).value:
        return {}
    try:
        entrada = _EntradaProceso()
        entrada.dwSize = ctypes.sizeof(entrada)
        procesos: Dict[int, Tuple[int, str]] = {}
        hay = kernel32.Process32FirstW(foto, ctypes.byref(entrada))
        while hay:
            procesos[entrada.th32ProcessID] = (entrada.th32ParentProcessID, entrada.szExeFile)
            hay = kernel32.Process32NextW(foto, ctypes.byref(entrada))
        return procesos
    finally:
        kernel32.CloseHandle(foto)


def proceso_de(handle: int) -> Optional[str]:
    pid = wintypes.ULONG()
    try:
        if not _kernel32().GetNamedPipeClientProcessId(handle, ctypes.byref(pid)) or not pid.value:
            return None
        procesos = _procesos()
    except OSError:
        return None
    return describir_proceso(pid.value, lambda p: procesos[p][1], lambda p: procesos[p][0])


def _descriptor_privado():
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    convertir = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convertir.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), wintypes.LPVOID]
    descriptor = wintypes.LPVOID()
    if not convertir(_SDDL, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return descriptor


class ServidorPipe:
    def __init__(self, agente: Agente, nombre: str):
        self.agente = agente
        self.nombre = nombre
        self._cerrado = threading.Event()
        self._descriptor = _descriptor_privado()
        self._atributos = _AtributosSeguridad(ctypes.sizeof(_AtributosSeguridad), self._descriptor, False)
        try:
            self._siguiente = self._instancia(primera=True)
        except OSError as error:
            if getattr(error, "winerror", None) == _winapi.ERROR_ACCESS_DENIED:
                raise ValueError(f"Ya hay un agente escuchando en {nombre}.") from None
            raise

    def _instancia(self, primera: bool = False) -> int:
        acceso = _winapi.PIPE_ACCESS_DUPLEX | (_winapi.FILE_FLAG_FIRST_PIPE_INSTANCE if primera else 0)
        return _winapi.CreateNamedPipe(
            self.nombre,
            acceso,
            _winapi.PIPE_WAIT | _RECHAZAR_REMOTOS,
            _winapi.PIPE_UNLIMITED_INSTANCES,
            _BUFFER,
            _BUFFER,
            0,
            ctypes.addressof(self._atributos),
        )

    @staticmethod
    def _cerrar(handle: int) -> None:
        try:
            _winapi.CloseHandle(handle)
        except OSError:
            pass

    def _aceptar(self) -> None:
        while not self._cerrado.is_set():
            handle = self._siguiente
            try:
                _winapi.ConnectNamedPipe(handle, False)
            except OSError as error:
                if self._cerrado.is_set():
                    return
                if getattr(error, "winerror", None) != _winapi.ERROR_PIPE_CONNECTED:
                    self._cerrar(handle)
                    self._siguiente = self._instancia()
                    continue
            if self._cerrado.is_set():
                self._cerrar(handle)
                return
            self._siguiente = self._instancia()
            threading.Thread(target=self._atender, args=(handle,), daemon=True).start()

    def _atender(self, handle: int) -> None:
        def recibir(cuanto: int) -> Optional[bytes]:
            partes = b""
            while len(partes) < cuanto:
                try:
                    trozo, _ = _winapi.ReadFile(handle, cuanto - len(partes))
                except OSError:
                    return None
                if not trozo:
                    return None
                partes += trozo
            return partes

        def enviar(datos: bytes) -> None:
            while datos:
                escritos, _ = _winapi.WriteFile(handle, datos)
                datos = datos[escritos:]

        try:
            atender(recibir, enviar, self.agente, proceso_de(handle))
        finally:
            self._cerrar(handle)

    def serve_forever(self) -> None:
        hilo = threading.Thread(target=self._aceptar, daemon=True)
        hilo.start()
        while hilo.is_alive() and not self._cerrado.is_set():
            hilo.join(0.5)

    def shutdown(self) -> None:
        self._cerrado.set()
        try:
            handle = _winapi.CreateFile(
                self.nombre,
                _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                0,
                _winapi.NULL,
                _winapi.OPEN_EXISTING,
                0,
                _winapi.NULL,
            )
            _winapi.CloseHandle(handle)
        except OSError:
            pass

    def server_close(self) -> None:
        self._cerrado.set()
        self._cerrar(self._siguiente)
        if self._descriptor:
            _kernel32().LocalFree(self._descriptor)
            self._descriptor = None
