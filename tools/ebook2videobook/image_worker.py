import gc, os, sys, json, time
from typing import Any
import torch
import diffusers
from PIL import Image

def pick_device(wanted:str)->str:
    # e2a device names: ROCm and Jetson builds of torch run through torch.cuda
    names = dict(cpu='cpu', cuda='cuda', rocm='cuda', jetson='cuda', xpu='xpu', mps='mps')
    found = dict(cpu=True, cuda=torch.cuda.is_available(), xpu=hasattr(torch, 'xpu') and torch.xpu.is_available(), mps=torch.backends.mps.is_available())
    device = names.get(wanted.lower(), '')
    if device and found[device]:
        return device
    return next((name for name in ('cuda', 'xpu', 'mps') if found[name]), 'cpu') if not device else 'cpu'

def free_memory(device:str)->None:
    gc.collect()
    if device in ('cuda', 'xpu', 'mps'):
        getattr(torch, device).empty_cache()

def load(model:dict, cache_dir:str, dtype:torch.dtype, **parts:Any)->Any:
    pipe = getattr(diffusers, model['pipeline']).from_pretrained(model['repo'], dtype=dtype, cache_dir=cache_dir, **parts)
    # a model made for few steps, published with a scheduler for many: burnt pictures without its own
    if model['scheduler']:
        pipe.scheduler = getattr(diffusers, model['scheduler']).from_config(pipe.scheduler.config)
    pipe.set_progress_bar_config(disable=True)
    return pipe

def encode_prompts(model:dict, cache_dir:str, dtype:torch.dtype, device:str, jobs:list[dict])->list[Any]:
    # the text encoder of FLUX.2 is as big as the model that draws: all the prompts first, then it leaves the memory
    pipe = load(model, cache_dir, dtype, transformer=None, vae=None).to(device)
    embeds = []
    with torch.inference_mode():
        for job in jobs:
            embeds.append(pipe.encode_prompt(prompt=job['prompt'], device=device)[0].cpu())
    del pipe
    free_memory(device)
    return embeds

def main(jobs_file:str)->int:
    with open(jobs_file, encoding='utf-8') as f:
        data = json.load(f)
    model, jobs, cache_dir = data['model'], data['jobs'], data['cache_dir']
    device = pick_device(data['device'])
    # bfloat16 on CPU too: half the memory, and faster where the CPU has it
    dtype = torch.bfloat16 if model['references'] or device == 'cpu' else torch.float16
    print(f"  {model['repo']} on {device}, {len(jobs)} pictures")
    if model['references']:
        embeds = encode_prompts(model, cache_dir, dtype, device, jobs)
        pipe = load(model, cache_dir, dtype, text_encoder=None, tokenizer=None).to(device)
    else:
        embeds = []
        pipe = load(model, cache_dir, dtype).to(device)
    failed = 0
    for i, job in enumerate(jobs):
        started = time.time()
        for attempt in range(2):
            try:
                options = dict(prompt_embeds=embeds[i].to(device)) if embeds else dict(prompt=job['prompt'])
                references = [Image.open(path).convert('RGB') for path in job['references'] if os.path.isfile(path)]
                if references:
                    options['image'] = references
                with torch.inference_mode():
                    result = pipe(**options, width=model['width'], height=model['height'], num_inference_steps=model['steps'], guidance_scale=model['guidance'],
                        generator=torch.Generator('cpu').manual_seed(job['seed'] + attempt * 1000))
                # the model's own safety checker blacks the picture out: another seed, then the picture before stays
                if any(getattr(result, 'nsfw_content_detected', None) or []):
                    raise ValueError('blacked out by the safety checker')
                result.images[0].save(f"{job['file']}.tmp", format='PNG')
                os.replace(f"{job['file']}.tmp", job['file'])
                print(f'  picture {i + 1}/{len(jobs)}, {time.time() - started:.0f} seconds', flush=True)
                break
            except Exception as e:
                print(f'  picture {i + 1}/{len(jobs)}: {type(e).__name__}: {e}', flush=True)
                free_memory(device)
        else:
            failed += 1
    return 1 if failed == len(jobs) else 0

if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
