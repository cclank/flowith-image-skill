import asyncio
import os
import argparse
import sys
import re
import time
import base64
import json
from patchright.async_api import async_playwright

# --- UTILS ---
def parse_prompt_args(prompt, ratio, count, resolution):
    """
    Parses the prompt for --ar and --count/--n overrides.
    Returns: (cleaned_prompt, ratio, count, resolution)
    """
    if not prompt: return "", ratio, count, resolution
    
    # 1. Aspect Ratio: --ar 16:9
    ar_match = re.search(r"--ar\s+(\d+:\d+)", prompt)
    if ar_match:
        ratio = ar_match.group(1)
        prompt = prompt.replace(ar_match.group(0), "").strip()

    # 2. Count: --count 4 or --n 4
    count_match = re.search(r"--(count|n)\s+(\d+)", prompt)
    if count_match:
        try:
            val = int(count_match.group(2))
            if val in [1, 2, 4]: 
                count = val
                prompt = prompt.replace(count_match.group(0), "").strip()
        except: pass

    # 3. Resolution: --res 4k or --4k
    # Check flags first
    for r in ["1k", "2k", "4k", "SD", "Standard"]:
        if f"--{r.lower()}" in prompt.lower():
            resolution = r
            prompt = re.sub(f"--{r}", "", prompt, flags=re.I).strip()
            break
    
    # Check key-value
    res_match = re.search(r"--(res|resolution)\s+(1k|2k|4k|SD|Standard)", prompt, re.I)
    if res_match:
        resolution = res_match.group(2)
        # normalize case if needed, but UI usually has specific cases. passing as is.
        prompt = prompt.replace(res_match.group(0), "").strip()

    prompt = re.sub(r'\s+', ' ', prompt).strip()
    return prompt, ratio, count, resolution

# --- GENERATOR CLASS ---
class FlowithGenerator:
    def __init__(self, user_data_dir="user_data", headless=False):
        self.user_data_dir = os.path.abspath(user_data_dir)
        self.headless = headless
        self.browser_context = None
        self.page = None
        self.queue = asyncio.Queue()
        self.running = True
        self.processed_images = set() # Track downloaded images to avoid duplicates

    async def start(self):
        """Initializes browser and starts background tasks."""
        print(f"Launching browser...")
        async with async_playwright() as p:
            args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
            self.browser_context = await p.chromium.launch_persistent_context(
                self.user_data_dir, headless=self.headless, args=args, viewport={"width": 1440, "height": 900}
            )
            self.page = self.browser_context.pages[0]
            
            # Navigate
            url = "https://flowith.net/"
            if os.path.exists("config.json"):
                try:
                    with open("config.json") as f:
                        c = json.load(f)
                        if c.get("canvas_url"): url = c["canvas_url"]
                except: pass
            
            print(f"Navigating to {url}")
            await self.page.goto(url, timeout=60000)
            
            # Wait for load
            try: await self.page.wait_for_selector("textarea", timeout=30000)
            except: pass

            # Start Workers
            input_task = asyncio.create_task(self.input_loop())
            process_task = asyncio.create_task(self.process_loop())
            download_task = asyncio.create_task(self.download_loop())

            await asyncio.gather(input_task, process_task, download_task)

    async def input_loop(self):
        """Reads stdin and puts requests into queue."""
        print("\n" + "="*50)
        print(">>> TYPE COMMANDS ANYTIME. (Format: prompt --ar 16:9 --count 2)")
        print(">>> 'q' to quit.")
        print("="*50 + "\n")
        
        while self.running:
            try:
                line = await asyncio.get_event_loop().run_in_executor(None, sys.stdin.readline)
                line = line.strip()
                if not line: continue
                
                if line.lower() in ['q', 'exit', 'quit']:
                    print("Exiting...")
                    self.running = False
                    await self.queue.put(None) # Sentinel
                    break
                
                # Parse
                item = {"raw": line}
                await self.queue.put(item)
                print(f"[QUEUED] '{line}'")
            except Exception as e:
                print(f"Input error: {e}")
                self.running = False
                break

    async def process_loop(self):
        """Consumes queue and controls browser to generate."""
        while self.running:
            item = await self.queue.get()
            if item is None: break # Sentinel
            
            try:
                raw = item["raw"]
                prompt, ratio, count, res = parse_prompt_args(raw, "2:3", 2, "2k")
                
                print(f"\n[PROCESSING] '{prompt}' (Ratio: {ratio}, Count: {count})")
                await self._set_parameters(ratio, count, res)
                await self._submit_prompt(prompt)
                
                # We don't wait for download here. We just trigger generation.
                print(f"[DONE] Request submitted. Background downloader will handle files.\n")
                
            except Exception as e:
                print(f"Processing failed: {e}")
            finally:
                self.queue.task_done()

    async def download_loop(self):
        """Constantly checks for new valid images and downloads them."""
        print("[BACKGROUND] Download manager started.")
        
        # Initial Scan: Mark existing images as processed to avoid re-downloading on restart
        try:
            print("[BACKGROUND] Scanning existing images to skip...")
            imgs = self.page.locator("img")
            cnt = await imgs.count()
            for i in range(cnt):
                try:
                    src = await imgs.nth(i).get_attribute("src")
                    if src and "http" in src:
                        self.processed_images.add(src)
                except: pass
            print(f"[BACKGROUND] Skipped {len(self.processed_images)} existing images.")
        except Exception as e:
            print(f"[BACKGROUND] Initial scan error: {e}")

        while self.running:
            try:
                # 1. Get all images
                imgs = self.page.locator("img")
                count = await imgs.count()
                
                # 2. Iterate
                processed_count_in_pass = 0
                
                for i in range(count):
                    # Unique ID based on src check?
                    # Or just rely on index first? Index shifts if new images added at top? 
                    # Usually chat/canvas appends at bottom.
                    # Let's use src as key.
                    
                    try:
                        img = imgs.nth(i)
                        src = await img.get_attribute("src")
                        
                        if not src or "http" not in src: 
                            # print(f"[DEBUG] Skip {i}: No valid src")
                            continue
                        
                        if src in self.processed_images: 
                            # print(f"[DEBUG] Skip {i}: Already processed")
                            continue 
                        
                        # Size check
                        box = await img.bounding_box()
                        if not box or box['width'] < 200 or box['height'] < 200: 
                            # print(f"[DEBUG] Skip {i}: Small box {box}")
                            continue
                        
                        # Loaded check
                        is_loaded = await img.evaluate("el => el.complete && el.naturalHeight !== 0")
                        if not is_loaded: 
                            # print(f"[DEBUG] Skip {i}: Not loaded")
                            continue
                        
                        print(f"[DEBUG] Found candidate {i}: {src[:30]}...")
                        
                        # Use fetch size check
                        b64 = await self.page.evaluate(f"""
                            async () => {{
                                try {{
                                    const r = await fetch('{src}');
                                    const b = await r.blob();
                                    return new Promise(res => {{
                                        const reader = new FileReader();
                                        reader.readAsDataURL(b);
                                        reader.onloadend = () => res(reader.result);
                                    }});
                                }} catch {{ return ""; }}
                            }}
                        """)
                        
                        if not b64 or "," not in b64: 
                            print(f"[DEBUG] Skip {i}: Fetch failed or empty")
                            continue
                        
                        data = base64.b64decode(b64.split(",", 1)[1])
                        if len(data) < 10000: 
                            print(f"[DEBUG] Skip {i}: Data too small ({len(data)})")
                            continue 
                        
                        # It's a valid new image!
                        fname = f"flowith_{int(time.time())}_{i}.png"
                        if not os.path.exists(fname):
                            with open(fname, "wb") as f: f.write(data)
                            print(f"\n[DOWNLOAD] Saved {fname} ({len(data)//1024} KB)")
                        
                        self.processed_images.add(src)
                        processed_count_in_pass += 1
                        
                    except Exception as e:
                        print(f"[DEBUG] Error checking image {i}: {e}")
                        pass
                
                if processed_count_in_pass > 0:
                     # print(f"[BACKGROUND] Processed {processed_count_in_pass} new images.")
                     pass
                     
            except Exception as e:
                print(f"BG Loop Error: {e}")
            
            await asyncio.sleep(5) # Check every 5s

    async def _set_parameters(self, ratio, count, resolution):
        """Helper to set UI parameters with robust logic."""
        page = self.page
        print(f"[DEBUG] Setting Parameters -> Ratio: {ratio}, Count: {count}, Res: {resolution}")

        # --- Ratio ---
        try:
            potential_ratios = page.get_by_text(re.compile(r"^\s*\d+\s*:\s*\d+\s*$"))
            nr = await potential_ratios.count()
            ratio_btn = None
            for i in range(nr):
                el = potential_ratios.nth(i)
                if await el.is_visible():
                     # Find parent button
                     cand = el
                     for _ in range(5):
                        if await cand.evaluate("el => el.tagName") == "BUTTON":
                            ratio_btn = cand
                            break
                        cand = cand.locator("..")
                     if not ratio_btn: ratio_btn = el.locator("..")
                     break
            
            if ratio_btn:
                await ratio_btn.click(force=True)
                await page.wait_for_timeout(300)
                # Select target
                candidates = page.locator("li, div, button, span").filter(has_text=ratio)
                best_cand = None
                min_len = 999
                num_cands = await candidates.count()
                for i in range(num_cands):
                    c = candidates.nth(i)
                    if await c.is_visible():
                        t = await c.inner_text()
                        if ratio in t and len(t) < 50 and len(t) < min_len:
                            min_len = len(t)
                            best_cand = c
                if best_cand: 
                    await best_cand.click(force=True)
                    print(f"[DEBUG] Set Ratio to {ratio}")
        except Exception as e: print(f"Ratio error: {e}")

        # --- Resolution ---
        try:
            # Check if active resolution matches target
            # Not easy to check active, so just try to set it.
            # Find resolution button (1k, 2k, 4k, Standard)
            # Heuristic: Find button with these texts
            res_defaults = ["1k", "2k", "4k", "Standard", "SD"]
            res_btn = None
            
            # Filter button that has one of these texts
            all_btns = page.locator("button")
            cnt = await all_btns.count()
            for i in range(cnt):
                b = all_btns.nth(i)
                if await b.is_visible():
                    t = await b.inner_text()
                    if any(r in t for r in res_defaults):
                        res_btn = b
                        break
            
            if res_btn:
                await res_btn.click(force=True)
                await page.wait_for_timeout(300)
                # Select
                cands = page.locator("li, div, button, span").filter(has_text=resolution)
                best_c = None
                m_len = 999
                nc = await cands.count()
                for i in range(nc):
                    c = cands.nth(i)
                    if await c.is_visible():
                        t = await c.inner_text()
                        if resolution in t and len(t) < 50 and len(t) < m_len:
                            m_len = len(t)
                            best_c = c
                if best_c: 
                    await best_c.click(force=True)
                    print(f"[DEBUG] Set Resolution to {resolution}")
        except Exception as e: print(f"Resolution error: {e}")

        # --- Count ---
        try:
             target_s = str(count)
             candidates = ["x 1", "x 2", "x 4", "x1", "x2", "x4"]
             count_pill = None
             curr = None
             
             for pat in candidates:
                 btns = page.locator("button").filter(has_text=pat)
                 nb = await btns.count()
                 for i in range(nb):
                     b = btns.nth(i)
                     if await b.is_visible():
                         t = await b.inner_text()
                         if len(t) < 10:
                             count_pill = b
                             match = re.search(r"\d+", t)
                             if match: curr = match.group(0)
                             break
                 if count_pill: break
             
             if count_pill:
                 print(f"[DEBUG] Current Count: {curr}, Target: {target_s}")
                 if curr != target_s:
                     await count_pill.click(force=True)
                     await page.wait_for_timeout(500)
                     
                     # Direct Strategy: Look for "x 2" or "2" directly
                     # Most dropdowns present "x 2" or just "2"
                     # We try specific patterns first
                     
                     patterns = [
                         f"x {target_s}",   # "x 2"
                         f"x{target_s}",     # "x2"
                         f"{target_s} images",
                         target_s            # "2" (Last resort)
                     ]
                     
                     found_opt = None
                     for pat in patterns:
                         # Use strict locator for the pattern
                         # But be careful with "2" matching "2k"
                         if pat == target_s:
                             # Strict exact match for single digit
                             opts = page.get_by_text(pat, exact=True)
                         else:
                             opts = page.get_by_text(pat)
                         
                         if await opts.count() > 0:
                             # Check visibility
                             for i in range(await opts.count()):
                                 cand = opts.nth(i)
                                 if await cand.is_visible():
                                     # Verify it's not "2k" or "12" if we fell back to generic
                                     txt = await cand.inner_text()
                                     if pat == target_s and ("k" in txt.lower() or ":" in txt): continue
                                     found_opt = cand
                                     break
                         if found_opt: break
                     
                     if found_opt:
                         await found_opt.click(force=True)
                         print(f"[DEBUG] Set Count to {target_s} (Clicked '{await found_opt.inner_text()}')")
                     else:
                         print(f"[DEBUG] Count option '{target_s}' NOT found. (Tried patterns: {patterns})")
        except Exception as e: print(f"Count error: {e}")

        # Close menus
        try: await page.mouse.click(0,0)
        except: pass

    async def _submit_prompt(self, prompt):
        """Fills and submits."""
        try:
            ta = self.page.locator("textarea").first
            await ta.click()
            await ta.fill(prompt)
            # await parse_prompt_args # Removed incorrect line
            await self.page.wait_for_timeout(500)
            await ta.press("Enter")
            
            # Click generator button if needed
            await self.page.wait_for_timeout(1000)
            btns = self.page.locator("button").filter(has_text=re.compile(r"Generate|Create|生成", re.I))
            if await btns.count() > 0:
                if await btns.first.is_visible():
                    await btns.first.click(force=True)
        except Exception as e:
            print(f"Submit error: {e}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("prompt", nargs="?", help="Initial Prompt")
    parser.add_argument("--headless", action="store_true")
    # Add other args just to avoid error if passed
    parser.add_argument("--model", default="Nana Banana Pro")
    parser.add_argument("--ratio", default="2:3")
    parser.add_argument("--count", default=2, type=int)
    parser.add_argument("--resolution", default="2k")
    parser.add_argument("--user-data-dir", default="user_data_flowith")
    args = parser.parse_args()

    gen = FlowithGenerator(args.user_data_dir, args.headless)
    
    # If initial prompt provided, queue it
    if args.prompt:
         # Manually reconstruct
         txt = args.prompt
         if args.ratio != "2:3": txt += f" --ar {args.ratio}"
         if args.count != 2: txt += f" --count {args.count}"
         gen.queue.put_nowait({"raw": txt})

    asyncio.run(gen.start())
