#!/bin/bash
# Run this once to install all wallpaper picker configs.
# Usage: bash setup-wallpaper.sh

set -e

# ─── 1. SCRIPT ───────────────────────────────────────────────────────────────
cat > ~/.config/hypr/wallpaper.sh << 'SCRIPT'
#!/bin/bash
WALL_DIR="$HOME/wallpapers/walls"

rm -rf ~/.cache/wofi

# Collect all wallpapers into an array
mapfile -t walls < <(find "$WALL_DIR" -type f \( -iname "*.jpg" -o -iname "*.jpeg" -o -iname "*.png" \) | sort)

[[ ${#walls[@]} -eq 0 ]] && exit 1

# Triple the list so scrolling feels infinite/looping in both directions
# wofi doesn't support true looping, but 3x gives the illusion well enough
menu() {
    for img in "${walls[@]}" "${walls[@]}" "${walls[@]}"; do
        printf "img:%s\0info:%s\n" "$img" "$img"
    done
}

choice=$(menu | wofi \
    -c ~/.config/wofi/wallpaper \
    -s ~/.config/wofi/style-wallpaper.css \
    --show dmenu)

[[ -z "$choice" ]] && exit 0

selected="${choice#img:}"
[[ -z "$selected" || ! -f "$selected" ]] && exit 1

# Set wallpaper
awww img "$selected" --transition-type grow --transition-fps 60 --transition-duration 0.4

# Generate pywal palette
wal -i "$selected" -n -q

# Kitty theme
cp "$HOME/.cache/wal/colors-kitty.conf" "$HOME/.config/kitty/current-theme.conf"
kill -USR1 $(pgrep kitty) 2>/dev/null || true

# Cava gradient colors
CAVA="$HOME/.config/cava/config"
color1=$(awk 'match($0, /color2='"'"'(.*)'"'"'/, a) { print a[1] }' ~/.cache/wal/colors.sh)
color2=$(awk 'match($0, /color3='"'"'(.*)'"'"'/, a) { print a[1] }' ~/.cache/wal/colors.sh)
sed -i "s/^gradient_color_1 = .*/gradient_color_1 = '$color1'/" "$CAVA"
sed -i "s/^gradient_color_2 = .*/gradient_color_2 = '$color2'/" "$CAVA"
pkill -USR2 cava 2>/dev/null || true

# Firefox
pywalfox update 2>/dev/null || true

# Swaync + swayosd
swaync-client --reload-css 2>/dev/null || true
pkill swayosd-server 2>/dev/null || true
swayosd-server & disown

# Save copy
cp "$selected" "$HOME/wallpapers/pywallpaper.jpg"

notify-send -a "System" "Wallpaper Updated" "$(basename "$selected")" -i "$selected"
SCRIPT

chmod +x ~/.config/hypr/wallpaper.sh


# ─── 2. WOFI CONFIG ──────────────────────────────────────────────────────────
cat > ~/.config/wofi/wallpaper << 'CONF'
width=1400
height=400
location=center
show=dmenu
allow_images=true
allow_markup=true
image_size=260
orientation=horizontal
halign=center
no_actions=true
hide_search=true
CONF


# ─── 3. CSS ──────────────────────────────────────────────────────────────────
cat > ~/.config/wofi/style-wallpaper.css << 'CSS'
@import url('/home/pletfarm/.cache/wal/colors-waybar.css');

* {
    font-family: monospace;
    font-size: 13px;
}

window {
    background-color: rgba(10, 10, 10, 0.95);
    border: 2px solid @color1;
    border-radius: 15px;
}

#outer-box {
    margin: 0;
    padding: 0;
}

/* Hide search bar entirely */
#input {
    min-height: 0;
    min-width: 0;
    max-height: 0;
    max-width: 0;
    opacity: 0;
    padding: 0;
    margin: 0;
    border: none;
}

#scroll {
    overflow-x: auto;
    overflow-y: hidden;
    padding: 20px 20px 20px 20px;
}

#inner-box {
    margin: 0;
    padding: 0;
}

#entry {
    margin: 0 10px;
    padding: 10px 10px 8px 10px;
    opacity: 0.4;
    transform: scale(0.82);
    transition: all 0.08s ease-out;
    border-radius: 14px;
    background: transparent;
    border: 2px solid transparent;
}

#entry:selected {
    opacity: 1.0;
    transform: scale(1.12);
    background: rgba(255, 255, 255, 0.04);
    border-color: @color1;
}

#img {
    border-radius: 10px;
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.5);
}

#entry:selected #img {
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.75);
}

#text {
    color: rgba(255, 255, 255, 0.5);
    font-size: 11px;
    margin-top: 8px;
    text-align: center;
}

#entry:selected #text {
    color: @color2;
    font-weight: bold;
}
CSS


echo "Done. Run: ~/.config/hypr/wallpaper.sh"
