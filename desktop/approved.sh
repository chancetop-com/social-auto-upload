#!/bin/sh
set -eu
umask 077
scripts=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
if [ "${0##*/}" = approved.sh ]; then exec /bin/sh "$scripts/bootstrap.sh" --approved "$@"; fi
root=${1:-"$HOME/Library/Application Support/social-auto-upload"}
mkdir -p -- "$root/state"
root=$(cd -- "$root" && pwd -P)
if [ -n "${SAU_CLIENT_ID:-}" ] && [ -f "$root/state/machine-id" ] && [ "$SAU_CLIENT_ID" != "$(cat "$root/state/machine-id")" ]; then
    echo "SAU_CLIENT_ID differs from the enrolled machine-id" >&2; exit 1
fi
if [ -f "$root/release-host.sh" ] && [ -f "$root/program/runtime/lib/python3.11/site-packages/sau_worker/auth.py" ]; then
    exec "$root/cli-service" start
fi
: "${SAU_CLIENT_ID:?Set the enrolled SAU_CLIENT_ID}" "${SAU_CLIENT_SECRET:?Set SAU_CLIENT_SECRET}"
base=${SAU_GATEWAY_URL:-https://publish-task-gateway-web-api.connexup-dev.net}
base=${base%/}
export base
/usr/bin/perl -MURI -MMIME::Base64 -e '
  $u=URI->new($ENV{base}); $h=$u->host // "";
  die "Invalid Gateway origin\n" unless $h && !$u->userinfo && !defined($u->query) && !defined($u->fragment)
    && ($u->scheme eq "https" || ($u->scheme eq "http" && $h =~ /^(localhost|127\.0\.0\.1|::1)$/));
  die "Invalid SAU_CLIENT_ID\n" unless $ENV{SAU_CLIENT_ID} =~ /\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z/;
  die "Invalid Base64 SAU_CLIENT_SECRET\n" unless encode_base64(decode_base64($ENV{SAU_CLIENT_SECRET}), "") eq $ENV{SAU_CLIENT_SECRET};'
stage=$(/usr/bin/mktemp -d "$root/.approval.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM
# Bootstrap uses three fixed endpoints. None takes query parameters.
req() {
    method=$1 url="$base$2" body_file=$3 output=$4
    /usr/bin/perl -MURI -MDigest::SHA=hmac_sha256 -MMIME::Base64 -MTime::HiRes=time -e '
      use strict; use warnings;
      my ($method,$url,$file)=@ARGV;
      my $uri=URI->new($url);
      my $timestamp=int(time()*1000);
      my $message=join("\n",$method,lc($uri->host),$uri->path,$timestamp);
      if (length $file) {
        open my $body,"<:raw",$file or die $!; local $/; $message .= "\n" . <$body>;
      }
      my $signature=encode_base64(hmac_sha256($message,decode_base64($ENV{SAU_CLIENT_SECRET})),"");
      print "x-client-id: $ENV{SAU_CLIENT_ID}\nx-timestamp: $timestamp\nx-hmac: $signature\n";' \
      "$method" "$url" "$body_file" > "$stage/headers"
    set -- --request "$method" --output "$output" --header "@$stage/headers"
    if [ -n "$body_file" ]; then set -- "$@" --header 'Content-Type: application/json' --data-binary "@$body_file"; fi
    if [ -n "${SAU_GATEWAY_CA_FILE:-}" ]; then set -- "$@" --cacert "$SAU_GATEWAY_CA_FILE"; fi
    /usr/bin/curl --disable --silent --show-error --fail --noproxy '*' --proto '=http,https' \
      --connect-timeout 10 --max-time 900 "$@" "$url"
}
/usr/bin/perl -MJSON::PP -e '
  sub load_file {local $/; open my $f, "<", $_[0] or die $!; return scalar <$f>}
  ($root,$target)=@ARGV;
  $r={machineId=>$ENV{SAU_CLIENT_ID},target=>$target};
  if (-f "$root/program/package.sha256") {
    $r->{sha256}=load_file("$root/program/package.sha256");
    $r->{revision}=decode_json(load_file("$root/program/release.json"))->{revision};
  } print encode_json($r)' "$root" "$target" > "$stage/request"
req POST /session/release/discover "$stage/request" "$stage/reply"
/usr/bin/perl -MJSON::PP -e '
  local $/; ($target,$stage,$existing)=@ARGV; open my $f,"<","$stage/reply" or die $!;
  my $reply=decode_json(<$f>); my $a=$reply->{assignment} // (!$existing ? $reply->{approved} : undef);
  die "No eligible release yet; retry after the current batch\n" unless $a;
  die "Invalid package source or pin\n" unless $a->{target} eq $target && $a->{revision}=~/^[a-f0-9]{40}\z/ &&
    $a->{sha256}=~/^[a-f0-9]{64}\z/ && $a->{url} eq "/session/release/packages/".$a->{sha256};
  for my $k (qw(revision sha256)) {open my $out,">","$stage/$k" or die $!; print $out $a->{$k};}
  if ($reply->{assignment}) {open my $out,">","$stage/assignment.json" or die $!; print $out encode_json($a)}' \
    "$target" "$stage" "$(test -d "$root/program" && echo 1 || echo 0)"
revision=$(cat "$stage/revision")
digest=$(cat "$stage/sha256")
req GET "/session/release/packages/$digest" "" "$stage/sau-desktop-$revision-$target.zip"
if [ -f "$stage/assignment.json" ]; then export SAU_BOOTSTRAP_ASSIGNMENT="$stage/assignment.json"; fi
# The installer runs in its own subshell with errexit enabled. A conditional
# invocation of a shell function would disable its failure checks.
set +e
install_pinned "$revision" "$digest" "$stage" "$root"
rc=$?
set -e
if [ "$rc" = 65 ] && [ -f "$stage/assignment.json" ]; then
    /usr/bin/perl -MJSON::PP -e '
      sub load_file {local $/; open my $f,"<",$_[0] or die $!; decode_json(<$f>)}
      ($a,$r)=map {load_file($_)} @ARGV; print encode_json({machineId=>$r->{machineId},
        batchId=>$a->{batchId},releaseId=>$a->{releaseId},phase=>"defect",
        reason=>"Verified native package failed the paired worker/CLI check"})' \
      "$stage/assignment.json" "$stage/request" > "$stage/defect"
    req POST /session/release/progress "$stage/defect" /dev/null
fi
exit "$rc"
