import argparse
import inspect
import os
from typing import Any, Protocol


class UnslothModel(Protocol):
    def save_pretrained(self, save_directory: str, *args: Any, **kwargs: Any) -> None: ...
    def push_to_hub_merged(
        self,
        repo_id: str,
        tokenizer: Any = None,
        *,
        save_method: str = "merged_16bit",
        token: str | None = None,
        **kwargs: Any,
    ) -> None: ...


POLICY_SYSTEM_PROMPT = (
    "You are an expert speech-to-text post-processor. "
    "Fix transcription misspellings, add correct casing and punctuation, "
    "and remove speech disfluencies (e.g., 'um', 'uh', false starts). "
    "Preserve the speaker's original meaning and exact phrasing. Do not summarize or rewrite."
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for model, dataset paths, LoRA settings, and training."""
    parser = argparse.ArgumentParser(
        description="Fine-tune ASR post-processor policy model with SFT."
    )
    parser.add_argument(
        "--repo-name",
        "--repo_name",
        dest="repo_name",
        type=str,
        default="unsloth/Qwen3.5-4B",
        help="Base Hugging Face model repo name to load.",
    )
    parser.add_argument(
        "--hf-repo",
        "--hf_repo",
        dest="hf_repo",
        type=str,
        default="pankaj0/qwen3.5-4b-asr-sft",
        help="Target Hugging Face Hub repo for uploading the trained adapter.",
    )
    parser.add_argument(
        "--train-path",
        "--train_path",
        dest="train_path",
        type=str,
        default="./datasets/sft_data_generation/data/sft_train.json",
        help="Path to the SFT training JSON file.",
    )
    parser.add_argument(
        "--eval-path",
        "--eval_path",
        dest="eval_path",
        type=str,
        default="./datasets/sft_data_generation/data/sft_eval.json",
        help="Path to the SFT evaluation JSON file.",
    )
    parser.add_argument(
        "--output-dir",
        dest="output_dir",
        type=str,
        default="./outputs",
        help="Directory for trainer checkpoints.",
    )
    parser.add_argument(
        "--save-dir",
        dest="save_dir",
        type=str,
        default="./outputs/final_adapter",
        help="Directory for saving the final LoRA adapter and tokenizer.",
    )
    parser.add_argument("--max-seq-length", type=int, default=2048)
    parser.add_argument(
        "--batch-size", type=int, default=4, help="Per-device train batch size."
    )
    parser.add_argument(
        "--eval-batch-size", type=int, default=4, help="Per-device eval batch size."
    )
    parser.add_argument("--gradient-accumulation-steps", type=int, default=8)
    parser.add_argument("--num-train-epochs", type=float, default=2.0)
    parser.add_argument(
        "--max-steps", type=int, default=-1, help="Override epochs when > 0."
    )
    parser.add_argument("--learning-rate", type=float, default=2e-4)
    parser.add_argument("--warmup-steps", type=float, default=0.1)
    parser.add_argument("--eval-steps", type=int, default=50)
    parser.add_argument("--save-steps", type=int, default=50)
    parser.add_argument("--logging-steps", type=int, default=10)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--lora-dropout", type=float, default=0.05)
    parser.add_argument(
        "--no-4bit", action="store_true", help="Disable 4-bit model loading."
    )
    parser.add_argument(
        "--no-push", action="store_true", help="Skip pushing the adapter to Hub."
    )
    return parser.parse_args(argv)


def _apply_chat_template(tokenizer: Any, messages: list[dict[str, str]]) -> str:
    """Format one chat conversation with enable_thinking disabled when supported."""
    kwargs: dict[str, Any] = {"tokenize": False, "add_generation_prompt": False}
    if "enable_thinking" in inspect.signature(tokenizer.apply_chat_template).parameters:
        kwargs["enable_thinking"] = False
    return tokenizer.apply_chat_template(messages, **kwargs)


def _process_batch_examples(
    batch: dict[str, list[str]], tokenizer: Any
) -> dict[str, list[str]]:
    """Format raw_asr and refined_text pairs into chat training text."""
    samples: list[str] = []
    for raw_asr, refined_text in zip(batch["raw_asr"], batch["refined_text"]):
        messages = [
            {"role": "system", "content": POLICY_SYSTEM_PROMPT},
            {"role": "user", "content": f"Raw transcript:\n{raw_asr}"},
            {"role": "assistant", "content": refined_text},
        ]
        samples.append(_apply_chat_template(tokenizer, messages))
    return {"text": samples}


def load_model_and_tokenizer(
    args: argparse.Namespace, device_map: dict[str, int] | None
):
    """Load the base model from args.repo_name and wrap it with LoRA adapters."""
    from unsloth import FastLanguageModel

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=args.repo_name,
        max_seq_length=args.max_seq_length,
        load_in_4bit=not args.no_4bit,
        device_map=device_map,
    )
    model = FastLanguageModel.get_peft_model(
        model,
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        lora_dropout=args.lora_dropout,
        bias="none",
        use_gradient_checkpointing="unsloth",
        random_state=3407,
        target_modules=[
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
    )
    return model, tokenizer


def format_dataset(train_path: str, eval_path: str, tokenizer: Any):
    """Load train and eval JSON datasets and map every sample to formatted chat text."""
    from datasets import load_dataset

    if not os.path.exists(train_path):
        raise FileNotFoundError(f"Training dataset not found: {train_path}")
    if not os.path.exists(eval_path):
        raise FileNotFoundError(f"Evaluation dataset not found: {eval_path}")

    train_data = load_dataset("json", data_files=train_path, split="train")
    eval_data = load_dataset("json", data_files=eval_path, split="train")

    train_data = train_data.map(
        lambda batch: _process_batch_examples(batch, tokenizer),
        batched=True,
        remove_columns=train_data.column_names,
    )
    eval_data = eval_data.map(
        lambda batch: _process_batch_examples(batch, tokenizer),
        batched=True,
        remove_columns=eval_data.column_names,
    )
    return train_data, eval_data


def get_chat_parts(repo_name: str) -> tuple[str, str]:
    """Return instruction and response markers matching the model's chat template."""
    if "llama" in repo_name.lower():
        return (
            "<|start_header_id|>user<|end_header_id|>\n\n",
            "<|start_header_id|>assistant<|end_header_id|>\n\n",
        )
    return ("<|im_start|>user\n", "<|im_start|>assistant\n")


def build_trainer(
    model: Any,
    tokenizer: Any,
    train_dataset: Any,
    eval_dataset: Any,
    args: argparse.Namespace,
):
    """Create SFTTrainer with response-only loss masking and step logging."""
    import torch
    from transformers.trainer_callback import (
        EarlyStoppingCallback,
        PrinterCallback,
        TrainerCallback,
    )
    from trl import SFTConfig, SFTTrainer
    from unsloth.chat_templates import train_on_responses_only

    class CustomPrinter(TrainerCallback):
        def on_log(self, cb_args, state, control, logs=None, **kwargs):
            if state.is_world_process_zero and logs:
                if "loss" in logs:
                    print(
                        f" steps : {state.global_step} | loss : {logs.get('loss')} | lr : {logs.get('learning_rate')}"
                    )
                if "eval_loss" in logs:
                    print(
                        f" [EVAL] steps : {state.global_step} | eval_loss : {logs.get('eval_loss')}"
                    )

    training_args = SFTConfig(
        load_best_model_at_end=True,
        metric_for_best_model="eval_loss",
        greater_is_better=False,
        output_dir=args.output_dir,
        eval_strategy="steps",
        eval_steps=args.eval_steps,
        save_strategy="steps",
        save_steps=args.save_steps,
        save_total_limit=2,
        num_train_epochs=args.num_train_epochs,
        max_steps=args.max_steps,
        per_device_train_batch_size=args.batch_size,
        per_device_eval_batch_size=args.eval_batch_size,
        gradient_accumulation_steps=args.gradient_accumulation_steps,
        learning_rate=args.learning_rate,
        optim="adamw_8bit",
        lr_scheduler_type="cosine",
        warmup_steps=args.warmup_steps,
        dataset_text_field="text",
        max_seq_length=args.max_seq_length,
        logging_steps=args.logging_steps,
        report_to="none",
        fp16=not torch.cuda.is_bf16_supported(),
        bf16=torch.cuda.is_bf16_supported(),
        ddp_find_unused_parameters=False,
    )

    trainer = SFTTrainer(
        model=model,
        tokenizer=tokenizer,
        args=training_args,
        train_dataset=train_dataset,
        eval_dataset=eval_dataset,
        callbacks=[CustomPrinter(), EarlyStoppingCallback(early_stopping_patience=3)],
    )
    instruction_part, response_part = get_chat_parts(args.repo_name)
    trainer = train_on_responses_only(
        trainer,
        instruction_part=instruction_part,
        response_part=response_part,
    )
    trainer.remove_callback(PrinterCallback)
    return trainer


def save_and_push_model(
    trainer: Any,
    model: UnslothModel,
    tokenizer: Any,
    args: argparse.Namespace,
    hf_token: str | None,
) -> None:
    """Save the trained LoRA adapter locally and push to Hugging Face Hub when enabled."""
    from huggingface_hub import create_repo

    trainer.accelerator.wait_for_everyone()
    if trainer.is_world_process_zero():
        print(f"Saving trained LoRA adapter locally to {args.save_dir}...")
        model.save_pretrained(args.save_dir)
        tokenizer.save_pretrained(args.save_dir)

        if hf_token and not args.no_push:
            print(f"Pushing trained model to Hugging Face Hub: {args.hf_repo}...")
            create_repo(args.hf_repo, token=hf_token, exist_ok=True)
            model.push_to_hub_merged(
                args.hf_repo,
                tokenizer,
                save_method="merged_16bit",
                token=hf_token,
            )


def main() -> None:
    """Run SFT training in linear order: args, model, dataset, train, save and push."""
    args = parse_args()
    local_rank = int(os.environ.get("LOCAL_RANK", 0))
    device_map = {"": local_rank}

    hf_token = None
    if not args.no_push:
        from huggingface_hub import get_token

        hf_token = os.environ.get("HF_TOKEN") or get_token()
        if local_rank == 0 and not hf_token:
            print(
                "[WARNING] No HF_TOKEN found (env var or cached Hugging Face login). "
                f"Will save locally to {args.save_dir} and skip Hub push."
            )

    model, tokenizer = load_model_and_tokenizer(args, device_map)
    train_dataset, eval_dataset = format_dataset(
        args.train_path, args.eval_path, tokenizer
    )
    trainer = build_trainer(model, tokenizer, train_dataset, eval_dataset, args)
    trainer.train()
    save_and_push_model(trainer, model, tokenizer, args, hf_token)
    print("[DONE]")


if __name__ == "__main__":
    main()
