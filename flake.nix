{
  description = "tapo-cloud: Tapo camera settings through the TP-Link cloud (ontapo)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "aarch64-linux" "x86_64-linux" "aarch64-darwin" "x86_64-darwin" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs:
        let
          py = pkgs.python3Packages;
          # github.com/noriellecruz/ontapo, MIT; not in nixpkgs
          ontapo = py.buildPythonPackage rec {
            pname = "ontapo";
            version = "0.1.0";
            pyproject = true;
            src = py.fetchPypi {
              inherit pname version;
              hash = "sha256-B3022PPQWZLJNhet3KwB1uvloY6woMFsvUAzu9iQXWM=";
            };
            build-system = [ py.hatchling ];
            dependencies = [ py.httpx ];
            pythonImportsCheck = [ "ontapo" ];
          };
        in
        {
          inherit ontapo;
          default = py.buildPythonApplication {
            pname = "tapo-cloud";
            version = "0.1.0";
            pyproject = true;
            src = ./.;
            build-system = [ py.setuptools ];
            dependencies = [ ontapo ];
            # the SD archiver; wrapPythonPrograms gives it this package and ontapo
            # monitor/ and an unwrapped tapo-pull (monitor/tapo-gaps.py reads its checks) under share/, as in the repo
            postInstall = ''
              install -Dm755 tapo-pull $out/bin/tapo-pull
              install -Dm755 tapo-pull $out/share/tapo-cloud/tapo-pull
              install -Dm644 -t $out/share/tapo-cloud/monitor monitor/*.py
              install -Dm755 contrib/tapo-rtsp.sh $out/bin/tapo-rtsp
            '';
            meta.mainProgram = "tapo-cloud";
          };
        });

      nixosModules.default = import ./nixos.nix self;

      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (_: [ self.packages.${pkgs.stdenv.hostPlatform.system}.ontapo ]))
            pkgs.ffmpeg-headless
          ];
        };
      });
    };
}
