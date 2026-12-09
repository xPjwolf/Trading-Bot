# Phone view (view only)

When `terminal.py` runs, it also starts a **view-only** page for your phone:

- **Home page**: prices for BTC, ETH, SOL and ZEC, a chart, and every bot's open trades. Each trade shows its entry, stop, target, live P&L and how long it has been open. Tap a trade to see it on the chart.
- **Full terminal** and **Journal** links at the bottom.
- It can't change anything. Pausing or resetting bots, saving keys, data checks and backups are all refused.
- It collects and saves nothing new. It only shows what the terminal already has.

On the PC it's at http://localhost:8766. That address only works on the PC itself. To open it from your phone, anywhere, use **Tailscale**. It's free and private to your own devices: nobody else can reach the page.

## One-time setup (about 5 minutes)

1. **PC**: install Tailscale from https://tailscale.com/download (Windows) and sign in.
2. **Phone**: install the Tailscale app (App Store or Google Play) and sign in with the **same account**.
3. **PC**: open Command Prompt and paste:

       tailscale serve --bg 8766

   It prints an address like `https://your-pc.tail1234.ts.net`. If it first asks you to turn on HTTPS, open the link it shows, click enable, then run the command again. You only do this once: it keeps working after restarts.
4. **Phone**: with Tailscale switched on, open that address. Add it to your home screen if you like.

## Good to know

- The PC must be on, awake, and running `terminal.py`. If it isn't, the page says "can't reach terminal" and keeps showing the last numbers it had.
- To stop sharing, run `tailscale serve reset` on the PC.
- Never use `tailscale funnel` for this. Funnel puts the page on the public internet.
