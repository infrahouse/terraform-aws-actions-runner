#!/bin/bash
# The user data of the instance that make runnerd-test-image makes the runnerd test's image from (SEC-95): a host
# with its slots built in, by the steps 2 to 4 and 7 of "Setup: Linux" in runnerd's README.
# tests/runnerd_image/__main__.py puts the runnerd commit in the first assignment below, launches the instance, and
# reads what this prints.
#
# Results go to the serial console, one line each: RUNNERD-TEST-IMAGE|<status>|<what>. The last one is BUILT, with the
# versions the image has, or FAILED: the tool then makes no image. Nothing here reads or holds a credential: the
# instance has no role, and runnerd's build never reads the token.
set -euo pipefail

runnerd_commit="@RUNNERD_COMMIT@"
slots=3
export HOME=/root
export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C
multipass=/snap/bin/multipass
build_config=/root/runnerd-test-image-build.json

say() { # say <status> <what>
    printf 'RUNNERD-TEST-IMAGE|%s|%s\n' "$1" "$2" | tee /dev/console
}

fail() { # fail <what>: the image can't be made
    say FAILED "$1"
    exit 1
}

step() { # step <what> <timeout in seconds> <command...>: runs it, times it, and fails the build if it fails
    local what=$1 limit=$2 started=$SECONDS status=0
    shift 2
    timeout "$limit" "$@" || status=$?
    if [ "$status" -ne 0 ]; then
        # What the step printed is on the console too: cloud-init copies this script's output there.
        fail "$what: exit $status after $((SECONDS - started)) s"
    fi
    say ok "$what: $((SECONDS - started)) s"
}

check() { # check <what> <command...>: fails the build unless the command succeeds
    local what=$1
    shift
    "$@" > /dev/null || fail "$what: not so"
    say ok "$what"
}

answers() { # answers <command...>: until it succeeds. multipassd restarts once after its install; apt may be locked
    until "$@" > /dev/null 2>&1; do sleep 3; done
}
export -f answers

is_not_enabled() { # is_not_enabled <unit>: installed, and neither enabled nor active
    [ "$(systemctl is-enabled "$1" || true)" = disabled ] && [ "$(systemctl is-active "$1" || true)" = inactive ]
}

trap 'fail "line $LINENO: $BASH_COMMAND"' ERR

# If nobody comes back for it, the instance terminates itself (its shutdown behavior is terminate). The schedule is in
# /run, so it isn't in the image.
shutdown -h +120
[ -c /dev/kvm ] || fail "no /dev/kvm: the instance has no nested virtualization"

# Step 2: Multipass with its refreshes held, nftables and Git.
step "snapd is ready" 600 snap wait system seed.loaded
step "install Multipass" 900 snap install multipass
step "hold Multipass's refreshes" 60 snap refresh --hold multipass
step "apt-get update" 300 bash -c "answers apt-get update -q"
step "install nftables and Git" 600 apt-get -o DPkg::Lock::Timeout=240 install -y -q nftables git
step "multipassd answers" 300 bash -c "answers $multipass version"
sleep 20
step "multipassd still answers" 300 bash -c "answers $multipass list"

# Step 3: runnerd, at the commit. A clone, so a host can be upgraded.
step "clone runnerd" 300 git clone -q https://github.com/infrahouse/runnerd.git /root/runnerd
step "check runnerd $runnerd_commit out" 60 git -C /root/runnerd checkout -q --detach "$runnerd_commit"

# Step 4: the slots' firewall rules, their loader and both units. runnerd.service stays off: Puppet starts it, once
# the host has its config.
install -d -m 0755 /etc/runnerd
install -m 0644 /root/runnerd/linux/slots.nft /root/runnerd/linux/slots-bridge-name.nft \
    /root/runnerd/linux/slots-bridge-ports.nft /etc/runnerd/
install -m 0755 /root/runnerd/linux/runnerd-slot-rules /usr/local/sbin/runnerd-slot-rules
install -m 0644 /root/runnerd/linux/runnerd-slot-rules.service /root/runnerd/linux/runnerd.service \
    /etc/systemd/system/
systemctl daemon-reload
step "load the slots' rules, now and at every boot" 120 systemctl enable --now runnerd-slot-rules.service
check "the rules of what a slot sends are loaded" nft list table inet runnerd_slots
check "the rule between slots is loaded" nft list table bridge runnerd_slots

# The slots, under the host name that Puppet's role writes: runnerd-1 to runnerd-3. token_file names no file: the
# build never reads it.
cat > "$build_config" << JSON
{
  "org": "infrahouse",
  "host": "runnerd",
  "multipass": "$multipass",
  "slots": $slots,
  "cpus": 2,
  "memory": "4G",
  "disk": "30G",
  "cloud_init": "/root/runnerd/base.yaml",
  "labels": ["runnerd-test-image"],
  "token_file": "/root/no-token",
  "reset": "snapshot"
}
JSON
# runnerd bounds its build at 2040 s, a slot whose launch hangs and is launched again included.
step "build $slots slots" 2100 python3 /root/runnerd/runnerd.py build --config "$build_config"
rm -f "$build_config"

# Step 7: this Multipass's names are those the rules expect.
step "check the bridge's and the ports' names" 600 /root/runnerd/linux/runnerd-check-names

# What the image must and mustn't have.
listing=$("$multipass" list --format csv)
snapshots=$("$multipass" list --snapshots --format csv)
echo "$listing"
echo "$snapshots"
[ "$(tail -n +2 <<< "$listing" | wc -l)" -eq "$slots" ] || fail "Multipass has other VMs than the $slots slots"
for n in $(seq "$slots"); do
    grep -q "^runnerd-$n,Stopped," <<< "$listing" || fail "slot runnerd-$n is missing, or isn't stopped"
    grep -q "^runnerd-$n,clean," <<< "$snapshots" || fail "slot runnerd-$n has no snapshot named clean"
done
say ok "$slots slots, stopped, each with its snapshot"
check "runnerd-slot-rules.service is enabled" systemctl is-enabled runnerd-slot-rules.service
check "runnerd.service is installed, neither enabled nor started" is_not_enabled runnerd.service
for file in /etc/apt/sources.list.d/infrahouse-release.sources /etc/runnerd/runnerd.json /etc/runnerd/github-token \
    /root/no-token /root/.aws; do
    [ ! -e "$file" ] || fail "the image would have $file"
done
say ok "no config, no release repository, no credential"

runner_version=$(sed -n 's/^ *RUNNER_VERSION=\([0-9.]*\)$/\1/p' /root/runnerd/base.yaml)
[ -n "$runner_version" ] || fail "base.yaml names no runner version"
multipass_version=$("$multipass" version | awk 'NR == 1 { print $2 }')
sync
say BUILT "runner=$runner_version multipass=$multipass_version runnerd=$(git -C /root/runnerd rev-parse HEAD)"
