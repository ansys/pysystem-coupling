# Copyright (C) 2021 - 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
#
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

from dataclasses import dataclass, fields
from enum import Enum
import json
import os
import pathlib
import re
import socket
from uuid import uuid4

from ansys.tools.common.cyberchannel import (
    LOOPBACK_HOSTS,
    create_channel,
    determine_uds_folder,
)
import grpc

from ansys.systemcoupling.core.client.private_uds_directory import PrivateUdsDirectory
from ansys.systemcoupling.core.client.syc_launch_script import path_to_system_coupling
from ansys.systemcoupling.core.syc_version import (
    SYC_VERSION_CONCAT,
    normalize_version,
)
from ansys.systemcoupling.core.util.logging import LOG

_IS_WINDOWS = os.name == "nt"
# Linux sun_path includes a trailing NUL in its 108-byte field.
_MAX_POSIX_UDS_PATH_BYTES = 107
_PRIVATE_UDS_PROTECTED_OPTIONS = {
    "--allow-remote-host",
    "--certs-folder",
    "--grpcport",
    "--host",
    "--port",
    "--transport-mode",
    "--uds-dir",
    "--uds-id",
}

_version_re = re.compile(r"\bv[0-9][0-9][0-9]\b")

_GRPC_CHANNEL_OPTIONS_JSON_ENV = "PYSYC_GRPC_CHANNEL_OPTIONS_JSON"
_GRPC_CHANNEL_OPTIONS_INT_ENV = {
    "PYSYC_GRPC_KEEPALIVE_TIME_MS": "grpc.keepalive_time_ms",
    "PYSYC_GRPC_KEEPALIVE_TIMEOUT_MS": "grpc.keepalive_timeout_ms",
    "PYSYC_GRPC_HTTP2_MAX_PINGS_WITHOUT_DATA": "grpc.http2.max_pings_without_data",
    "PYSYC_GRPC_HTTP2_MIN_TIME_BETWEEN_PINGS_MS": "grpc.http2.min_time_between_pings_ms",
    "PYSYC_GRPC_HTTP2_MIN_PING_INTERVAL_WITHOUT_DATA_MS": (
        "grpc.http2.min_ping_interval_without_data_ms",
    ),
}
_GRPC_CHANNEL_OPTIONS_BOOL_ENV = {
    "PYSYC_GRPC_KEEPALIVE_PERMIT_WITHOUT_CALLS": "grpc.keepalive_permit_without_calls",
}


class ConnectionType(Enum):
    """Enum containing the various gRPC connection options that
    are supported.

    Note that not all options are supported in all contexts. For
    example, in the case of calling ``launch()`` to launch a process
    and connect to it, only local host connections are currently supported.
    """

    SECURE_LOCAL = 1
    """The usual default. This selects a supported secure local
    connection type appropriate for the platform and server version.
    In practice, this is ``UNIX_DOMAIN_SOCKETS`` or
    ``WINDOWS_NAMED_USER_AUTHENTICATION``."""
    UNIX_DOMAIN_SOCKETS = 2
    """Use a standard Unix domain socket to connect. This is the
    default on Linux and may be supported on Windows in some cases."""
    WINDOWS_NAMED_USER_AUTHENTICATION = 3
    """A local connection with additional authentication that ensures
    the client and server are running as the same Windows user. This
    is only available on Windows and is the default secure local
    connection type if UDS is not available."""
    MTLS_LOCAL = 4
    """A local connection authenticated using mutual TLS."""
    MTLS_REMOTE = 5
    """A remote connection authenticated using mutual TLS."""
    INSECURE_LOCAL = 6
    """A local connection with no authentication mechanism. Should not
    normally be used, but might be necessary for certain older server
    versions."""
    INSECURE_REMOTE = 7
    """A remote connection with no authentication mechanism. Should not
    normally be used, but might be necessary for certain older server
    versions."""


class _TransportMode(str, Enum):
    """Enum containing the different modes of connection."""

    INSECURE, UDS, MTLS, WNUA = ("insecure", "uds", "mtls", "wnua")


class StartupArgumentCategory(Enum):
    """Enum containing the form of the startup arguments relating to the
    gRPC transport.

    The category is associated with a given server version. Depending on
    the version and any installed service pack, the arguments might take the
    new or old form.
    """

    OLD_ARGUMENTS = 0
    NEW_OR_OLD_ARGUMENTS = 1
    NEW_ARGUMENTS = 2


@dataclass
class _ConnectionOptions:
    transport_mode: _TransportMode = _TransportMode.INSECURE
    allow_remote_host: bool = False
    port: int | None = None
    host: str = "127.0.0.1"
    certs_folder: str | None = None
    uds_service: str = "systemcoupling"
    uds_dir: str | None = None
    uds_id: str | None = None


class StartupAndConnectionInfo:
    """Encapsulates most of the considerations relating to choice of
    connection type."""

    def __init__(self, launching: bool, connection_type: ConnectionType, **kwargs):
        self._launching = launching
        self._private_uds_directory = None

        version = kwargs.pop("version", "")

        self._exe_path = None
        if launching:
            self._exe_path = path_to_system_coupling(version)

            if version:
                version_str = version
            elif m := _version_re.search(self._exe_path):
                # Use .../vNNN/... from path
                version_str = m.group(0)[1:]
            else:
                # Fall back to the default version
                version_str = SYC_VERSION_CONCAT

        else:
            version_str = version if version else SYC_VERSION_CONCAT

        # Store normalised version info
        self._version = normalize_version(version_str)
        self._version_category = _grpc_argument_category(self._version)

        self._options = self._make_options(connection_type, **kwargs)

    def executable_path(self) -> str | None:
        """Return the path to the executable to be launched.

        If ``launching`` was not specified, this is ``None``.
        """
        return self._exe_path

    def command_line_arguments(self) -> list[str]:
        """Return the list of command line arguments based on the current transport
        options.

        This is valid to call only if the server is a version that
        definitely or possibly supports the new format.
        """
        opt = self._options
        args = ["--grpc", f"--transport-mode={opt.transport_mode.value}"]
        port = self._get_port()
        match opt.transport_mode:
            case _TransportMode.UDS:
                # Always send uds-dir as some older versions might be
                # inconsistent with us about the default location.
                args.append(f"--uds-dir={self._get_uds_folder()}")
                if opt.uds_id:
                    args.append(f"--uds-id={opt.uds_id}")
            case _TransportMode.WNUA:
                args.append(f"--port={port}")
            case _TransportMode.MTLS:
                args.append(f"--port={port}")
                if opt.allow_remote_host:
                    args.append("--allow-remote-host")
                    args.append(f"--host={opt.host}")
                if opt.certs_folder:
                    args.append(f"--certs-folder={opt.certs_folder}")
            case _TransportMode.INSECURE:
                args.append(f"--port={port}")
                if opt.allow_remote_host:
                    args.append("--allow-remote-host")
                    args.append(f"--host={opt.host}")
        return args

    @property
    def startup_argument_category(self) -> StartupArgumentCategory:
        """Returns the `StartupArgumentCategory` based on the assumed version.

        This informs the caller which form of command line arguments to use
        when System Coupling is launched.
        """
        return self._version_category

    @property
    def is_insecure_connection_requested(self) -> bool:
        """Returns whether an insecure connection type was specified."""
        return self._options.transport_mode == _TransportMode.INSECURE

    def old_command_line_arguments(self) -> list[str]:
        """Returns the command line argument in the `old` server format.

        This is valid to call only if the server is a version that
        definitely or possibly supports the old format.
        """
        opt = self._options
        if self._version_category == StartupArgumentCategory.NEW_ARGUMENTS:
            raise RuntimeError(
                f"The assumed version of the System Coupling server"
                f" {self._version[0]}.{self._version[1]} does not accept the old"
                " command line format."
            )
        if opt.transport_mode != _TransportMode.INSECURE:
            raise RuntimeError(
                "You must specify an insecure connection type to be able "
                "to use the requested version of System Coupling."
            )
        return [f"--grpcport={opt.host}:{self._get_port()}"]

    def get_server_channel(self) -> grpc.Channel:
        """Return the gRPC server channel object appropriate for the
        requested connection type.
        """
        opt = self._options
        if opt.transport_mode == _TransportMode.INSECURE:
            LOG.warning(
                "The System Coupling session will be connected in insecure gRPC mode. "
                "This mode is not recommended. Refer to the 'launch()' API "
                "documentation for secure connection options."
            )

        LOG.info(f"Creating gRPC channel with transport mode: {opt.transport_mode}")
        grpc_options = _grpc_channel_options_from_env()
        if grpc_options:
            LOG.info(f"Applying gRPC channel options from environment: {grpc_options}")
        return create_channel(
            opt.transport_mode.value,
            host=opt.host,
            port=opt.port,
            uds_service=opt.uds_service,
            uds_dir=opt.uds_dir,
            uds_id=opt.uds_id,
            certs_dir=opt.certs_folder,
            grpc_options=grpc_options,
        )

    def _make_options(
        self, connection_type: ConnectionType, **kwargs
    ) -> _ConnectionOptions:
        relevant_args = {}
        for field in fields(_ConnectionOptions):
            if value := kwargs.get(field.name):
                if field.name == "port":
                    value = int(value)
                relevant_args[field.name] = value

        options = _ConnectionOptions(**relevant_args)

        match connection_type:
            case ConnectionType.SECURE_LOCAL:
                options.transport_mode = (
                    _TransportMode.UDS
                    if self._is_uds_supported()
                    else _TransportMode.WNUA
                )
                # If UDS, uds_id will be set later if not already set
            case ConnectionType.UNIX_DOMAIN_SOCKETS:
                if not self._is_uds_supported():
                    raise RuntimeError(
                        "Unix Domain Sockets are not supported for "
                        "the version of the server in use."
                    )
                if options.host not in LOOPBACK_HOSTS:
                    raise ValueError(
                        "UDS transport only supports localhost connections."
                    )
                options.transport_mode = _TransportMode.UDS
                # uds_id will be set later if not already set
            case ConnectionType.WINDOWS_NAMED_USER_AUTHENTICATION:
                if not _IS_WINDOWS:
                    raise ValueError(
                        "Windows Named User Authentication (WNUA) is only supported on Windows."
                    )
                if options.host not in LOOPBACK_HOSTS:
                    raise ValueError(
                        "Remote host connections are not supported with WNUA."
                    )
                options.transport_mode = _TransportMode.WNUA
            case ConnectionType.MTLS_LOCAL:
                if options.host not in LOOPBACK_HOSTS:
                    raise ValueError(
                        "Remote host connections are not supported with"
                        " selected connection type, 'MTLS_Local'."
                    )
                options.transport_mode = _TransportMode.MTLS
                options.certs_folder = self._get_certs_folder(options.certs_folder)
            case ConnectionType.MTLS_REMOTE:
                options.transport_mode = _TransportMode.MTLS
                options.allow_remote_host = True
                options.certs_folder = self._get_certs_folder(options.certs_folder)
            case ConnectionType.INSECURE_LOCAL:
                if options.host not in LOOPBACK_HOSTS:
                    raise ValueError(
                        "Remote host connections are not supported with"
                        " selected connection type, 'Insecure_Local'."
                    )
                options.transport_mode = _TransportMode.INSECURE
            case ConnectionType.INSECURE_REMOTE:
                options.transport_mode = _TransportMode.INSECURE
                options.allow_remote_host = True

        if options.transport_mode == _TransportMode.UDS:
            if not options.uds_id:
                generated_id = uuid4().hex
                options.uds_id = (
                    generated_id[:16]
                    if self._launching and not _IS_WINDOWS
                    else generated_id
                )

        return options

    def _is_uds_supported(self):
        # NEW_ARGUMENTS is a proxy for supporting UDS on Windows as it
        # indicates a version where the server side gRPC supports UDS.
        # UDS support on Windows also requires client side support, which
        # depends on the Python gRPC version. In practice, we should always
        # be beyond the version where gRPC started supporting UDS on Windows,
        # but we can assume it will be checked in the 'cyberchannel' module.
        return (
            not _IS_WINDOWS
            or self._version_category == StartupArgumentCategory.NEW_ARGUMENTS
        )

    def _get_uds_folder(self) -> pathlib.Path:
        return determine_uds_folder(self._options.uds_dir)

    def prepare_private_uds_directory(self) -> PrivateUdsDirectory | None:
        """Provision a private POSIX endpoint directory before launching a server."""
        if (
            not self._launching
            or _IS_WINDOWS
            or self._options.transport_mode != _TransportMode.UDS
            or self._private_uds_directory is not None
        ):
            return self._private_uds_directory

        directory = PrivateUdsDirectory(self._get_uds_folder())
        socket_filename = (
            f"{self._options.uds_service}-{self._options.uds_id}.sock"
            if self._options.uds_id
            else f"{self._options.uds_service}.sock"
        )
        socket_path = directory.path / socket_filename
        if len(os.fsencode(socket_path)) > _MAX_POSIX_UDS_PATH_BYTES:
            directory.close()
            raise ValueError(
                "The private UDS socket path exceeds the supported local path length. "
                "Specify a shorter uds_dir or working home directory."
            )

        self._options.uds_dir = str(directory.path)
        self._private_uds_directory = directory
        return directory

    def validate_extra_args(self, extra_args: list[str] | None) -> None:
        """Reject server transport overrides that would desynchronize private UDS."""
        if self._private_uds_directory is None or not extra_args:
            return

        for argument in extra_args:
            option = argument.split("=", maxsplit=1)[0]
            if any(
                protected_option.startswith(option)
                for protected_option in _PRIVATE_UDS_PROTECTED_OPTIONS
            ):
                raise ValueError(
                    f"extra_args cannot override '{option}' when using a private "
                    "local UDS connection. Select the connection type through "
                    "connection_type instead."
                )

    def _get_certs_folder(self, specified_folder: str | None) -> str:
        # Explicit setting overrides other options
        if folder := (specified_folder or os.environ.get("ANSYS_GRPC_CERTIFICATES")):
            return folder
        else:
            # Fall back to default location
            return "certs"

    def _get_port(self) -> int:
        if self._options.port is None:
            self._options.port = _find_port()
        return self._options.port


def _grpc_channel_options_from_env() -> list[tuple[str, object]] | None:
    options: dict[str, object] = {}

    raw_options = os.environ.get(_GRPC_CHANNEL_OPTIONS_JSON_ENV)
    if raw_options:
        try:
            parsed = json.loads(raw_options)
            if isinstance(parsed, dict):
                for key, value in parsed.items():
                    options[str(key)] = value
            elif isinstance(parsed, list):
                for item in parsed:
                    if (
                        isinstance(item, (list, tuple))
                        and len(item) == 2
                        and isinstance(item[0], str)
                    ):
                        options[item[0]] = item[1]
                    else:
                        raise ValueError(
                            "Items must be [name, value] pairs when JSON is a list."
                        )
            else:
                raise ValueError(
                    "JSON content must be an object or list of [name, value] pairs."
                )
        except Exception as exc:
            LOG.warning(
                f"Ignoring invalid {_GRPC_CHANNEL_OPTIONS_JSON_ENV} value: {exc}"
            )

    for env_var, grpc_key in _GRPC_CHANNEL_OPTIONS_INT_ENV.items():
        value = os.environ.get(env_var)
        if value is None:
            continue
        try:
            options[grpc_key] = int(value)
        except ValueError:
            LOG.warning(f"Ignoring invalid integer value for {env_var}: '{value}'")

    for env_var, grpc_key in _GRPC_CHANNEL_OPTIONS_BOOL_ENV.items():
        value = os.environ.get(env_var)
        if value is None:
            continue
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            options[grpc_key] = 1
        elif lowered in ("0", "false", "no", "off"):
            options[grpc_key] = 0
        else:
            LOG.warning(f"Ignoring invalid boolean value for {env_var}: '{value}'")

    if not options:
        return None
    return list(options.items())


def _grpc_argument_category(version: tuple[int, int]) -> StartupArgumentCategory:
    """Categorise version into `StartupArgumentCategory`."""
    if version < (24, 2):
        return StartupArgumentCategory.OLD_ARGUMENTS
    if version in ((24, 2), (25, 1), (25, 2)):
        return StartupArgumentCategory.NEW_OR_OLD_ARGUMENTS
    else:
        return StartupArgumentCategory.NEW_ARGUMENTS


def _find_port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]
