{ config, lib, pkgs, ... }:

let
  cfg = config.services.trading-mcp;
  source = lib.fileset.toSource {
    root = ../..;
    fileset = lib.fileset.unions [
      ../../pyproject.toml
      ../../uv.lock
      ../../servers/trading/pyproject.toml
      (lib.fileset.fileFilter (file: file.hasExt "py") ../../servers/trading/src)
    ];
  };
  runner = pkgs.writeShellApplication {
    name = "trading-mcp";
    runtimeInputs = [ pkgs.uv pkgs.python313 ];
    text = ''
      export UV_PROJECT_ENVIRONMENT="$PWD/venvs/${baseNameOf (toString source)}-${baseNameOf (toString pkgs.python313)}"
      export UV_CACHE_DIR="$CACHE_DIRECTORY/uv"
      export UV_PYTHON_DOWNLOADS=never
      if [ ! -f "$UV_PROJECT_ENVIRONMENT/.ready" ]; then
        uv sync --project ${source} --locked --package trading-mcp --no-dev \
          --no-install-workspace --no-build --python ${lib.getExe pkgs.python313}
        touch "$UV_PROJECT_ENVIRONMENT/.ready"
      fi
      export PYTHONPATH="${source}/servers/trading/src"
      exec "$UV_PROJECT_ENVIRONMENT/bin/python" -m trading_mcp.server "$@"
    '';
  };
in {
  options.services.trading-mcp = {
    enable = lib.mkEnableOption "Trading MCP";
    package = lib.mkOption {
      type = lib.types.package;
      default = runner;
      description = "Trading MCP package or the default launcher backed by uv.lock";
    };
    configFile = lib.mkOption {
      type = lib.types.str;
      description = "Root-readable source path of the host-local TOML";
    };
    port = lib.mkOption {
      type = lib.types.port;
      default = 8080;
      description = "Local HTTP port for the health check";
    };
  };

  config = lib.mkIf cfg.enable {
    users.groups.trading-mcp = { };
    users.users.trading-mcp = { isSystemUser = true; group = "trading-mcp"; };
    systemd.services.trading-mcp = {
      description = "Trading MCP Server";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      environment = {
        XDG_STATE_HOME = "/var/lib/trading-mcp";
        PYTHONDONTWRITEBYTECODE = "1";
        LD_LIBRARY_PATH = lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib pkgs.glib pkgs.zlib ];
      };
      serviceConfig = {
        Type = "exec";
        User = "trading-mcp";
        Group = "trading-mcp";
        StateDirectory = [ "trading-mcp" "trading-mcp/venvs" ];
        StateDirectoryMode = "0700";
        WorkingDirectory = "/var/lib/trading-mcp";
        CacheDirectory = "trading-mcp";
        CacheDirectoryMode = "0700";
        ExecPaths = [ "/var/lib/trading-mcp/venvs" ];
        UMask = "0077";
        LoadCredential = "config.toml:${cfg.configFile}";
        ExecStart = "${cfg.package}/bin/trading-mcp --config %d/config.toml";
        Restart = "on-failure";
        RestartSec = "5s";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectHome = true;
        ProtectSystem = "strict";
      };
    };
    environment.systemPackages = [
      (pkgs.writeShellScriptBin "trading-mcp-health" ''
        exec ${lib.getExe pkgs.curl} --fail --silent --show-error \
          --max-time 15 http://127.0.0.1:${toString cfg.port}/healthz
      '')
    ];
  };
}
