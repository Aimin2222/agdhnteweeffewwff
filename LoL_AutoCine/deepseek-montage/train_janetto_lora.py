"""Train a janetto LoRA on Qwen2.5-VL-3B (Colab, free T4).

Run in Google Colab:
  !pip install -q unsloth
  upload janetto_captions.jsonl + janetto_frames/
  run this script
"""
# from unsloth import FastVisionModel
# from unsloth.trainer import UnslothVisionDataCollator
# from trl import SFTTrainer, SFTConfig
# from PIL import Image
# import json
# from pathlib import Path
#
# MODEL = "Qwen/Qwen2.5-VL-3B-Instruct"
# OUT = "qwen2.5-vl-3b-janetto"
#
# def load_dataset(jsonl_path):
#     rows = []
#     # errors="replace": a caption file saved on Japanese
#     # Windows may not be clean UTF-8; skip broken rows
#     # (blank line, bad JSON, missing caption/prompt/image)
#     # instead of aborting the whole training run.
#     for line in Path(jsonl_path).read_text(
#             encoding="utf-8",
#             errors="replace").splitlines():
#         if not line.strip():
#             continue
#         try:
#             r = json.loads(line)
#         except ValueError:
#             continue
#         if not isinstance(r, dict):
#             continue
#         caption = r.get("caption")
#         prompt = r.get("prompt")
#         image_path = r.get("image")
#         if not all(isinstance(v, str) and v.strip()
#                    for v in (caption, prompt, image_path)):
#             continue
#         if not Path(image_path).is_file():
#             continue
#         try:
#             with Image.open(image_path) as im:
#                 image = im.convert("RGB")
#         except Exception:
#             continue
#         rows.append({
#             "messages": [
#                 {"role": "user", "content": [
#                     {"type": "image"},
#                     {"type": "text",
#                      "text": prompt}]},
#                 {"role": "assistant",
#                  "content": caption.strip()},
#             ],
#             "images": [image],
#         })
#     if not rows:
#         raise SystemExit(
#             "No usable rows: fill captions in "
#             "janetto_captions.jsonl and upload janetto_frames/")
#     return rows
#
# model, tokenizer = FastVisionModel.from_pretrained(
#     MODEL, load_in_4bit=True,
#     use_gradient_checkpointing="unsloth")
# model = FastVisionModel.get_peft_model(
#     model, finetune_vision_layers=True,
#     finetune_language_layers=True,
#     finetune_attention_modules=True,
#     finetune_mlp_modules=True,
#     r=16, lora_alpha=32, lora_dropout=0.05,
#     bias="none", random_state=3407)
#
# data = load_dataset("janetto_captions.jsonl")
# trainer = SFTTrainer(
#     model=model, tokenizer=tokenizer,
#     data_collator=UnslothVisionDataCollator(
#         model, tokenizer),
#     train_dataset=data,
#     args=SFTConfig(
#         per_device_train_batch_size=2,
#         gradient_accumulation_steps=4,
#         warmup_steps=5, max_steps=120,
#         learning_rate=2e-4,
#         fp16=True, logging_steps=10,
#         save_steps=60, output_dir="outputs",
#         report_to="none"),
# )
# trainer.train()
# model.save_pretrained_merged(
#     OUT, tokenizer, save_method="merged_16bit")
# model.save_pretrained_gguf(
#     OUT, tokenizer,
#     quantization_method="q4_k_m")
# print(f"Done. Download {OUT}-Q4_K_M.gguf")

if __name__ == "__main__":
    print("Run this script in Google Colab.")
    print("1. !pip install -q unsloth")
    print("2. Upload janetto_captions.jsonl + janetto_frames/")
    print("3. Uncomment the code above and run.")