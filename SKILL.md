---
name: flowith-image-skill
description: Automates image generation on Flowith.net using patchright. Supports "Nana Banana Pro" model with configurable prompt, aspect ratio, image count, and resolution (2k/4k). Features async processing and automatic background downloading.
---

# Flowith Image Generation Skill

This skill automates the process of generating images on `https://flowith.net/` using a persistent browser session.

## Usage

1.  **First Run**: The script will open a browser. You must manually log in to Flowith.net. The session will be saved.
2.  **Subsequent Runs**: The script will automatically navigate, select the specified model and settings, input the prompt, and start generation.

## Requirements

-   `patchright`
-   `playwright` browsers installed (`playwright install chromium`)
-   Network access to `flowith.net`

## Implementation Details

The skill uses `scripts/driver.py` to control the browser. It defaults to:
-   Model: Nana Banana Pro
-   Aspect Ratio: 16:9
-   Image Count: 2
-   Resolution: 2k

## Scripts

-   `scripts/driver.py`: The main automation script.
