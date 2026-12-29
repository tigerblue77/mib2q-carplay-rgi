# The SD card's side of an update from the phone, run by update.rs with /bin/sh -c.
#   begin          finds the M.I.B. card and makes an empty mod.new on it
#   finish CARD    puts mod.new in the place of mod, which stays on the card as mod.old
# Prints card=PATH, then result=ready, no_card or failed. The package was checked file by file.
CARDS=${CP_UPDATE_CARDS:-/fs/sda0 /fs/sdb0}      # override only for a host test
OURS=carplay/build_info.txt

end() { sync; echo "result=$1"; exit 0; }
# In a subshell, because a failed redirection on ":" ends a POSIX shell.
can_write() { ( : > "$1/.carplay_write_test" ) 2>/dev/null && rm -f "$1/.carplay_write_test"; }

case $1 in
begin)
    for card in $CARDS; do
        # The folders of M.I.B., and never the card that holds the maps.
        [ -d "$card/apps" ] && [ -d "$card/esd" ] && [ ! -d "$card/navDatabase" ] || continue
        can_write "$card" || { mount -uw "$card" 2>/dev/null; can_write "$card"; } || continue
        rm -rf "$card/mod.new"
        mkdir "$card/mod.new" || end failed
        echo "card=$card"
        end ready
    done
    end no_card ;;
finish)
    card=$2
    [ -f "$card/mod.new/$OURS" ] || end failed
    # The driver's own MFi identity is not part of the package (docs/wireless-carplay/FILE_MFI.md).
    if [ -d "$card/mod/mfi" ]; then
        mkdir "$card/mod.new/mfi" || end failed
        for name in certificate.p7b identity.pk8; do
            [ ! -f "$card/mod/mfi/$name" ] || cp "$card/mod/mfi/$name" "$card/mod.new/mfi/$name" || end failed
        done
    fi
    # Only our own older packages are deleted: another script the driver keeps there is not ours.
    if [ -d "$card/mod" ]; then
        for old in "$card/mod.old" "$card/mod.old2" "$card/mod.old3" "$card/mod.old4" ''; do
            [ -n "$old" ] || end failed
            [ ! -f "$old/$OURS" ] || rm -rf "$old"
            [ -e "$old" ] || break
        done
        sync
        mv "$card/mod" "$old" || end failed
        if ! mv "$card/mod.new" "$card/mod"; then
            mv "$old" "$card/mod"
            end failed
        fi
    else
        mv "$card/mod.new" "$card/mod" || end failed
    fi
    end ready ;;
esac
