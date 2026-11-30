#!/bin/sh
set -eu
umask 077
scripts=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
if [ "${0##*/}" = approved.sh ]; then exec /bin/sh "$scripts/bootstrap.sh" --approved "$@"; fi
root=${1:-"$HOME/Library/Application Support/social-auto-upload"}
mkdir -p -- "$root/state"
root=$(cd -- "$root" && pwd -P)
if [ -f "$root/cli-service" ]; then
    if [ ! -f "$root/release-host.sh" ] || [ ! -f "$root/program/release.revision" ]; then
        echo "This directory requires a fresh signed desktop installation" >&2; exit 1
    fi
    exec "$root/cli-service" start
fi
: "${SAU_CLIENT_SECRET:?Set SAU_CLIENT_SECRET}"
base=${SAU_GATEWAY_URL:-https://publish-task-gateway-web-api.connexup-dev.net}
base=${base%/}
export base
/usr/bin/perl -MURI -MMIME::Base64 -e '
  $u=URI->new($ENV{base}); $h=$u->host // "";
  die "Invalid Gateway origin\n" unless $h && !$u->userinfo && !defined($u->query) && !defined($u->fragment)
    && ($u->scheme eq "https" || ($u->scheme eq "http" && $h =~ /^(localhost|127\.0\.0\.1|::1)$/));
  die "Invalid Base64 SAU_CLIENT_SECRET\n" unless encode_base64(decode_base64($ENV{SAU_CLIENT_SECRET}), "") eq $ENV{SAU_CLIENT_SECRET};'
stage=$(/usr/bin/mktemp -d "$root/.approval.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM
# Bootstrap uses fixed endpoints. None takes query parameters.
req() {
    method=$1 url="$base$2" body_file=$3 output=$4 session_token=${5:-}
    /usr/bin/perl -MURI -MDigest::SHA=hmac_sha256 -MMIME::Base64 -MTime::HiRes=time -e '
      use strict; use warnings;
      my ($method,$url,$file,$token)=@ARGV;
      my $uri=URI->new($url);
      my $timestamp=int(time()*1000);
      my $message=join("\n",$method,lc($uri->host),$uri->path,$timestamp);
      if (length $file) {
        open my $body,"<:raw",$file or die $!; local $/; $message .= "\n" . <$body>;
      }
      my $signature=encode_base64(hmac_sha256($message,decode_base64($ENV{SAU_CLIENT_SECRET})),"");
      print "x-timestamp: $timestamp\nx-hmac: $signature\n";
      print "x-client-id: $ENV{SAU_CLIENT_ID}\n" if defined($ENV{SAU_CLIENT_ID}) && length($ENV{SAU_CLIENT_ID});
      print "x-session-token: $token\n" if defined($token) && length($token);' \
      "$method" "$url" "$body_file" "$session_token" > "$stage/headers"
    set -- --request "$method" --output "$output" --header "@$stage/headers"
    if [ -n "$body_file" ]; then set -- "$@" --header 'Content-Type: application/json' --data-binary "@$body_file"; fi
    if [ -n "${SAU_GATEWAY_CA_FILE:-}" ]; then set -- "$@" --cacert "$SAU_GATEWAY_CA_FILE"; fi
    /usr/bin/curl --disable --silent --show-error --fail --noproxy '*' --proto '=http,https' \
      --connect-timeout 10 --max-time 900 "$@" "$url"
}
if [ -f "$root/state/machine-id" ]; then
    machine_id=$(tr -d '[:space:]' < "$root/state/machine-id")
else
    machine_id=$(/usr/bin/uuidgen | tr '[:upper:]' '[:lower:]')
fi
if [ -f "$root/state/session-token" ]; then
    session_token=$(tr -d '[:space:]' < "$root/state/session-token")
else
    /usr/bin/perl -MJSON::PP -e 'print encode_json({deviceId=>$ARGV[0]})' "$machine_id" > "$stage/auth_req"
    req POST /auth/session "$stage/auth_req" "$stage/auth_reply"
    session_token=$(/usr/bin/perl -MJSON::PP -e '
      local $/; open my $f,"<",$ARGV[0] or die $!;
      my $r=decode_json(<$f>);
      die "Invalid session token\n" unless ($r->{token} // "") =~ /\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z/;
      print $r->{token};' "$stage/auth_reply")
fi
export SAU_BOOTSTRAP_MACHINE_ID="$machine_id" SAU_BOOTSTRAP_SESSION_TOKEN="$session_token"
/usr/bin/perl -MJSON::PP -e 'print encode_json({machineId=>$ARGV[0],target=>$ARGV[1]})' \
    "$machine_id" "$target" > "$stage/request"
req POST /session/release/discover "$stage/request" "$stage/reply" "$session_token"
/usr/bin/perl -MJSON::PP -e '
  local $/; ($target,$stage)=@ARGV; open my $f,"<","$stage/reply" or die $!;
  my $reply=decode_json(<$f>); my $a=$reply->{assignment} // $reply->{approved};
  die "No eligible release yet; retry after the current batch\n" unless $a;
  die "Invalid release revision or target\n" unless $a->{target} eq $target && $a->{revision}=~/^[a-f0-9]{40}\z/;
  open my $out,">","$stage/revision" or die $!; print $out $a->{revision};
  if ($reply->{assignment}) {open my $ao,">","$stage/assignment.json" or die $!; print $ao encode_json($a)}' \
    "$target" "$stage"
revision=$(cat "$stage/revision")
if [ -f "$stage/assignment.json" ]; then export SAU_BOOTSTRAP_ASSIGNMENT="$stage/assignment.json"; fi
# The installer runs in its own subshell with errexit enabled. A conditional
# invocation of a shell function would disable its failure checks.
set +e
install_pinned "$revision" "$root"
rc=$?
set -e
if [ "$rc" = 65 ] && [ -f "$stage/assignment.json" ]; then
    /usr/bin/perl -MJSON::PP -e '
      sub load_file {local $/; open my $f,"<",$_[0] or die $!; decode_json(<$f>)}
      ($a,$r)=map {load_file($_)} @ARGV; print encode_json({machineId=>$r->{machineId},
        batchId=>$a->{batchId},releaseId=>$a->{releaseId},phase=>"defect",
        reason=>"Verified native release failed the paired worker/CLI check"})' \
      "$stage/assignment.json" "$stage/request" > "$stage/defect"
    req POST /session/release/progress "$stage/defect" /dev/null "$session_token"
fi
exit "$rc"
