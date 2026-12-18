import argparse
import inspect
import os
from collections import defaultdict
from typing import Any

POLICY_SYSTEM_PROMPT = (
    "You are an expert speech-to-text post-processor. "
    "Fix transcription misspellings, add correct casing and punctuation, "
    "and remove speech disfluencies (e.g., 'um', 'uh', false starts). "
    "Preserve the speaker's original meaning and exact phrasing. Do not summarize or rewrite."
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for SFT model evaluation."""
    parser = argparse.ArgumentParser(
        description="Evaluate SFT ASR post-processor model."
    )
    parser.add_argument(
        "--repo-name",
        "--model-name",
        dest="repo_name",
        type=str,
        default="pankaj0/qwen3.5-4b-asr-sft",
        help="Model repo name or local adapter directory to evaluate.",
    )
    parser.add_argument(
        "--eval-dataset",
        "--eval-path",
        dest="eval_dataset",
        type=str,
        default="./datasets/sft_data_generation/data/sft_eval.json",
        help="Path to the evaluation JSON file.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=16,
        help="Batch size used during batched evaluation.",
    )
    parser.add_argument(
        "--max-new-tokens",
        type=int,
        default=1024,
        help="Maximum tokens generated per sample.",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=None,
        help="Optional cap on number of evaluation samples.",
    )
    parser.add_argument(
        "--audit-view",
        action="store_true",
        help="Run sample-by-sample and print raw_asr, refined_text, expected, and metrics.",
    )
    parser.add_argument(
        "--metrics",
        action="store_true",
        help="Run batched evaluation and print overall and per-category metrics (default).",
    )
    return parser.parse_args(argv)


def load_model(repo_name: str):
    """Load the fine-tuned model and left-padded tokenizer for inference."""
    from unsloth import FastLanguageModel

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=repo_name,
        max_seq_length=2048,
        dtype=None,
        load_in_4bit=True,
        trust_remote_code=True,
    )
    FastLanguageModel.for_inference(model)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = "left"
    return model, tokenizer


def load_datasets(dataset_path: str):
    """Load evaluation samples from a JSON dataset file."""
    from datasets import Dataset

    if not os.path.exists(dataset_path):
        raise FileNotFoundError(f"Eval dataset not found: {dataset_path}")
    return Dataset.from_json(dataset_path)


def build_user_prompt(sample: dict[str, Any]) -> str:
    """Build the exact user prompt format used during SFT training."""
    return f"Raw transcript:\n{sample['raw_asr']}"


def build_base_message(system_prompt: str, user_prompt: str) -> list[dict[str, str]]:
    """Build a system + user chat message list."""
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _apply_chat_template(
    tokenizer: Any,
    conversations: list[dict[str, str]] | list[list[dict[str, str]]],
    device: Any,
    padding: bool = False,
):
    """Tokenize one conversation or a batch with enable_thinking disabled when supported."""
    kwargs: dict[str, Any] = {
        "tokenize": True,
        "add_generation_prompt": True,
        "return_dict": True,
        "return_tensors": "pt",
    }
    if padding:
        kwargs["padding"] = True
    if "enable_thinking" in inspect.signature(tokenizer.apply_chat_template).parameters:
        kwargs["enable_thinking"] = False
    return tokenizer.apply_chat_template(conversations, **kwargs).to(device)


def format_input(tokenizer: Any, user_prompt: str, system_prompt: str, device: Any):
    """Format a single user prompt for generation."""
    messages = build_base_message(system_prompt, user_prompt)
    return _apply_chat_template(tokenizer, messages, device, padding=False)


def format_batch(
    tokenizer: Any, eval_samples: list[dict[str, Any]], system_prompt: str, device: Any
):
    """Format a batch of eval samples with left padding for batched generation."""
    conversations = [
        build_base_message(system_prompt, build_user_prompt(sample))
        for sample in eval_samples
    ]
    return _apply_chat_template(tokenizer, conversations, device, padding=True)


def decode_output(
    tokenizer: Any, raw_output: Any, prompt_len: int, row: int = 0
) -> str:
    """Slice away prompt tokens and decode the generated assistant reply."""
    generated_tokens = raw_output[row][prompt_len:]
    return tokenizer.decode(generated_tokens, skip_special_tokens=True).strip()


def calculate_metrics(predicted_text: str, sample: dict[str, Any]) -> dict[str, float]:
    """Compute WER, CER, and exact-match score against sample['refined_text']."""
    expected_text = sample["refined_text"].strip()
    pred = predicted_text.strip()
    from jiwer import cer, wer

    wer_score = float(wer(expected_text, pred))
    cer_score = float(cer(expected_text, pred))
    return {
        "wer": wer_score,
        "cer": cer_score,
        "exact_match": 1.0 if pred == expected_text else 0.0,
    }


def store_result(
    metrics_result: dict[str, float],
    category: str,
    category_scores: dict[str, list[dict[str, float]]],
    all_scores: list[dict[str, float]],
) -> None:
    """Store one sample's metric dictionary into overall and per-category lists."""
    all_scores.append(metrics_result)
    category_scores[category].append(metrics_result)


def print_results(
    all_scores: list[dict[str, float]],
    category_scores: dict[str, list[dict[str, float]]],
) -> None:
    """Print overall and per-category average WER, CER, and exact match."""
    if not all_scores:
        print("No samples evaluated.")
        return

    n = len(all_scores)
    avg_wer = sum(s["wer"] for s in all_scores) / n
    avg_cer = sum(s["cer"] for s in all_scores) / n
    avg_exact = sum(s["exact_match"] for s in all_scores) / n

    print("\n=== EVAL SUMMARY ===")
    print(
        f"Total samples: {n} | Avg WER: {avg_wer:.4f} ({avg_wer * 100:.2f}%) "
        f"| Avg CER: {avg_cer:.4f} ({avg_cer * 100:.2f}%) "
        f"| Exact match: {avg_exact * 100:.2f}%"
    )
    print("\n=== METRICS BY CATEGORY ===")
    for cat, items in sorted(
        category_scores.items(),
        key=lambda item: sum(m["wer"] for m in item[1]) / len(item[1]),
        reverse=True,
    ):
        cnt = len(items)
        cat_wer = sum(m["wer"] for m in items) / cnt
        cat_cer = sum(m["cer"] for m in items) / cnt
        print(f"{cat:<32} | WER: {cat_wer:.4f} | CER: {cat_cer:.4f} ({cnt} samples)")


def main() -> None:
    """Run SFT evaluation in audit-view or batched metrics mode."""
    import torch

    args = parse_args()
    eval_dataset = load_datasets(args.eval_dataset)
    if args.max_samples is not None:
        eval_dataset = eval_dataset.select(
            range(min(args.max_samples, len(eval_dataset)))
        )

    model, tokenizer = load_model(args.repo_name)
    category_scores: dict[str, list[dict[str, float]]] = defaultdict(list)
    all_scores: list[dict[str, float]] = []

    if args.audit_view:
        with torch.inference_mode():
            for i, sample in enumerate(eval_dataset):
                user_prompt = build_user_prompt(sample)
                input_tokens = format_input(
                    tokenizer, user_prompt, POLICY_SYSTEM_PROMPT, model.device
                )
                input_len = input_tokens["input_ids"].shape[-1]
                output = model.generate(
                    **input_tokens,
                    max_new_tokens=args.max_new_tokens,
                    do_sample=False,
                )
                text = decode_output(tokenizer, output, input_len)
                metrics_result = calculate_metrics(text, sample)
                category = sample.get("category", "uncategorized")
                store_result(metrics_result, category, category_scores, all_scores)
                print(f"---------------- sample_{i} ({category}) --------------------")
                print(f"raw_asr      : {sample['raw_asr']}")
                print(f"refined_text : {text}")
                print(f"expected     : {sample['refined_text']}")
                print(
                    f"metrics      : WER={metrics_result['wer']:.4f} | CER={metrics_result['cer']:.4f}"
                )
    else:
        with torch.inference_mode():
            for start in range(0, len(eval_dataset), args.batch_size):
                batch_samples = [
                    eval_dataset[i]
                    for i in range(
                        start, min(start + args.batch_size, len(eval_dataset))
                    )
                ]
                input_tokens = format_batch(
                    tokenizer, batch_samples, POLICY_SYSTEM_PROMPT, model.device
                )
                input_len = input_tokens["input_ids"].shape[-1]
                outputs = model.generate(
                    **input_tokens,
                    max_new_tokens=args.max_new_tokens,
                    do_sample=False,
                )
                for row, sample in enumerate(batch_samples):
                    text = decode_output(tokenizer, outputs, input_len, row)
                    metrics_result = calculate_metrics(text, sample)
                    category = sample.get("category", "uncategorized")
                    store_result(metrics_result, category, category_scores, all_scores)
                print(f"evaluated {start + len(batch_samples)}/{len(eval_dataset)}")

    print_results(all_scores, category_scores)


if __name__ == "__main__":
    main()
