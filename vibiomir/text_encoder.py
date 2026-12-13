"""Pinned BGE-M3 vectors (CLS pooling, L2) with plain truncation; GPU when available.

Matches the S08 corpus vectors for texts up to 512 tokens. Longer texts are truncated
(S08 averaged windows instead), which is fine for questions and short passages.
"""
from .dense_models import MODELS


class Encoder:
    def __init__(self, *, cache_dir=None, batch_size=64, max_length=512):
        import torch
        from transformers import AutoModel, AutoTokenizer
        spec = MODELS['bge_m3']
        self.torch, self.batch_size, self.max_length = torch, batch_size, max_length
        self.device = 'cuda' if torch.cuda.is_available() else 'cpu'
        self.tokenizer = AutoTokenizer.from_pretrained(spec['model_id'], revision=spec['revision'], cache_dir=cache_dir, use_fast=True)
        self.model = AutoModel.from_pretrained(spec['model_id'], revision=spec['revision'], cache_dir=cache_dir,
                                               dtype=torch.float16 if self.device == 'cuda' else torch.float32).eval().to(self.device)

    def encode(self, texts):
        import numpy as np
        output = np.empty((len(texts), self.model.config.hidden_size), dtype='float32')
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))  # similar lengths -> less padding
        for start in range(0, len(order), self.batch_size):
            index = order[start:start + self.batch_size]
            batch = self.tokenizer([texts[i] for i in index], padding=True, truncation=True, max_length=self.max_length,
                                   return_tensors='pt').to(self.device)
            with self.torch.inference_mode():
                hidden = self.model(**batch).last_hidden_state[:, 0]
                output[index] = self.torch.nn.functional.normalize(hidden.float(), p=2, dim=1).cpu().numpy()
        return output
