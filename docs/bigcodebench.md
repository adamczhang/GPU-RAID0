# Looping Qwen4 35B on BigCodeBench

The comparison ran the same 500 locally reference-verified BigCodeBench v0.1.4 Instruct tasks in both
modes. That subset includes 76 Hard tasks, 300 other tasks with longer reference solutions, and
124 controls. Each arm used one greedy sample per task, seed 17, thinking enabled, and a
4,096-token output cap covering reasoning and the visible answer. These are scores on this
local subset. [BigCodeBench dataset](https://huggingface.co/datasets/bigcode/bigcodebench)

| Looping | Pass@1 | Output tokens | Reasoning tokens/task | Tokens/sec | Wall time | Hit cap (blank) |
|:---|---:|---:|---:|---:|---:|---:|
| Off | 42.6% (213/500) | 921,344 | 1,106 | 4,390 | 209.9 s | 54 (35) |
| On | 46.8% (234/500) | 774,377 | 876 | 3,005 | 257.7 s | 21 (14) |

Aggregate throughput is completion tokens divided by the elapsed request run. Wall time starts
with the first request and ends with the last response. The model is already loaded, and grading
runs separately. A blank capped response returned no visible answer. All 1,000 requests in this
comparison completed without API errors or recorded scheduler preemption.

Looping gained 21 net passes, used 16% fewer output tokens, and took 47.8 seconds longer. The
measured throughput fell 31.5%. On the 76 Hard tasks, the pass count rose from 18 to 22.

## Configuration

- Engine and adapter mode use [Radiance 2.8 with Radiance Looper](https://github.com/adamczhang/Radiance-Looper/tree/looper-2.8)
  and [0xBakeer HC-Cascade v4.0 FP32](https://huggingface.co/0xBakeer/HC-Cascade-v4.0-Qwen4-35B-A3B).
- The [Davetha Qwen4-35B-A3B Radiance IQ4R-V4 DFlash2 model](https://huggingface.co/davetha/Qwen4-35B-A3B-Radiance-IQ4R-V4-DFlash2)
  ran as four TP1 replicas on four Radeon AI PRO R9700s at 32 slots each. GPU Tune Performance
  set a 270 W power cap and a 2,800 MHz Radeon-reported memory ceiling per card.
- Both arms used INT8 KV, 16,384 maximum context per slot, 1,024 batched tokens, an adaptive DFlash2
  window up to seven drafts, and one shared 19.07 GiB pinned n-gram table per run. The router
  used `affinity = false`. The mode toggle was `looper-mode: off` or `looper-mode: hc-cascade`.
- The 256-task pilots at the same output cap measured 4,642 to 5,167 tokens/sec with Looping off
  and 2,695 to 2,705 tokens/sec with it on when moving from C100 to C128. The scored comparison
  used C128 for both modes.

For a shared table, set the same `ngram-placement: "ram=/dev/shm/qwen4-shared-ngram"` on the model in
the Radiance worker template. Create that directory before launching the raid. Start from the
[HC-Cascade model example](https://github.com/adamczhang/Radiance-Looper/blob/looper-2.8/docs/HC-CASCADE.md)
and use the benchmark settings above for the four-card run. Check the Radiance placement log for
one shared table and verify that all four workers map its inode.

```sh
mkdir -m 700 /dev/shm/qwen4-shared-ngram
./gpu-raid0 start --template qwen4.yaml --name qwen4-c128 --gpus 4 --tp 1 \
    --slots 32 --set max-num-seqs=32
./gpu-raid0 status --name qwen4-c128
```

Run the request client against the router’s chat-completions endpoint. Then stop the raid with
`./gpu-raid0 stop --name qwen4-c128` before starting the other mode. Radiance 2.8 implements
the shared pinned allocation. GPU-RAID0 supplies the common worker configuration and routes
requests among the replicas.
