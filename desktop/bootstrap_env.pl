# Load the macOS installer configuration before uv or a Python is available.
# Match python-dotenv's literal (interpolate=False), process-environment-first values.
use strict;
use warnings;

my $file = shift;
open my $fh, '<:raw', $file or die "Cannot open worker configuration: $!\n";
my $text = do { local $/; <$fh> } // '';
close $fh;
$text =~ s/^\xEF\xBB\xBF//;
$text =~ s/\r\n?/\n/g;
my %values;
my %esc = (a => "\a", b => "\b", f => "\f", n => "\n", r => "\r", t => "\t", v => "\x0b");
pos($text) = 0;
while (pos($text) < length($text)) {
    $text =~ /\G\s*/gc;
    last if pos($text) == length($text);
    next if $text =~ /\G\#[^\r\n]*/gc;
    # A final bare declaration supersedes an earlier binding without setting it.
    if ($text =~ /\G(?:export[^\S\r\n]+)?(?:'([^']+)'|([^\s=\#]+))[^\S\r\n]*(?:\#[^\r\n]*)?(?:\r\n|\r|\n|\z)/gc) {
        delete $values{$1 // $2};
        next;
    }
    if ($text =~ /\G(?:export[^\S\r\n]+)?(?:'([^']+)'|([^\s=\#]+))[^\S\r\n]*=([^\S\r\n]*)/gc) {
        my ($key, $space) = ($1 // $2, $3);
        my $value;
        if ($text =~ /\G'((?:\\.|[^'\\])*)'/gcs) {
            $value = $1;
            $value =~ s/\\(['\\])/$1/g;
        } elsif ($text =~ /\G"((?:\\.|[^"\\])*)"/gcs) {
            $value = $1;
            $value =~ s/\\([abfnrtv"'\\])/$esc{$1} \/\/ $1/ge;
        } elsif ($text =~ /\G(?!['"])([^\r\n]*)/gc) {
            $value = $1;
            $value =~ s/\s+\#.*$|\s+$//g;
            $value = '' if length($space) && $value =~ /^\#/;
        }
        if (defined($value) && $text =~ /\G[^\S\r\n]*(?:\#[^\r\n]*)?(?:\r\n|\r|\n|\z)/gc) {
            $values{$key} = $value;
            next;
        }
    }
    $text =~ /\G[^\r\n]*(?:\r\n|\r|\n|\z)/gc;
}
unless (($ENV{PYTHON_DOTENV_DISABLED} // '') =~ /^(?:1|true|t|yes|y)$/i) {
    for my $key (keys %values) {
        $ENV{$key} = $values{$key} unless exists $ENV{$key};
    }
}
$ENV{SAU_BOOTSTRAP_ENV_LOADED} = 1;
exec { $ARGV[0] } @ARGV or die "Cannot start worker installer: $!\n";
