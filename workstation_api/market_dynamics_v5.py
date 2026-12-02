"""Custom V5 joint market-dynamics network; optional PyTorch research only."""
import torch
from torch import nn
from torch.nn import functional as F


class MarketDynamicsV5(nn.Module):
    """Past 5-minute snapshots, index candle CNN and masked dynamic bank attention.

    All inputs end at the completed decision candle. Missing values are supplied
    as zero plus an explicit availability channel. Regimes are soft latent
    experts, not externally assigned bull/bear labels.
    """
    def __init__(self, banks, bank_features, technical, peers, global_features,
                 horizons, width=96, experts=4):
        super().__init__()
        if not banks or width < 16 or experts < 2 or not horizons:
            raise ValueError("Invalid V5 architecture")
        self.horizons = tuple(horizons)
        self.bank_count = banks
        self.width = width
        self.bank = nn.Sequential(nn.Linear(bank_features, width), nn.LayerNorm(width), nn.GELU())
        self.identity = nn.Parameter(torch.randn(banks, width)*.02)
        self.index = nn.Sequential(nn.Linear(technical, width), nn.LayerNorm(width), nn.GELU())
        self.query = nn.Linear(width, width)
        self.key = nn.Linear(width, width)
        self.value = nn.Linear(width, width)
        self.lag = nn.Parameter(torch.zeros(width))
        self.peer = nn.Sequential(nn.Linear(peers, width//2), nn.LayerNorm(width//2), nn.GELU())
        self.global_context = nn.Sequential(nn.Linear(global_features, width//2), nn.LayerNorm(width//2), nn.GELU())
        self.fusion = nn.Sequential(nn.Linear(3*width+1, width), nn.LayerNorm(width), nn.GELU(), nn.Dropout(.10))
        self.temporal = nn.GRU(width, width, batch_first=True)
        self.candle = nn.Sequential(nn.Conv1d(8, width//2, 3, padding=1), nn.GELU(),
                                    nn.Conv1d(width//2, width, 3, padding=1), nn.GELU(),
                                    nn.AdaptiveAvgPool1d(1))
        self.state = nn.Sequential(nn.Linear(2*width, width), nn.LayerNorm(width), nn.GELU())
        self.horizon = nn.Embedding(len(horizons), width)
        self.router = nn.Linear(width, experts)
        self.experts = nn.ModuleList(nn.Sequential(nn.Linear(width, width), nn.GELU(),
                                                    nn.Dropout(.10), nn.Linear(width, width))
                                     for _ in range(experts))
        self.movement = nn.Linear(width, 1)
        self.sign = nn.Linear(width, 1)
        self.magnitude = nn.Linear(width, 4)
        self.passage = nn.Linear(width, 3)
        self.timing = nn.Linear(width, 1)

    def encode(self, candle, technical, banks, bank_valid, peers, global_features, history_valid):
        b,t,n,_ = banks.shape
        if n != self.bank_count or technical.shape[:2] != (b,t):
            raise ValueError("Invalid V5 input dimensions")
        idx = self.index(technical)
        valid = bank_valid.bool() & history_valid.bool()[:,:,None]
        tokens = self.bank(banks) + self.identity
        previous = torch.cat((torch.zeros_like(tokens[:,:1]), tokens[:,:-1]), dim=1)+self.lag
        past_valid = torch.cat((torch.zeros_like(valid[:,:1]), valid[:,:-1]), dim=1)
        kv = torch.cat((tokens, previous), dim=2)
        allowed = torch.cat((valid, past_valid), dim=2)
        score = (self.query(idx)[:,:,None,:]*self.key(kv)).sum(-1)/(self.width**.5)
        # Explicit renormalization makes the all-unavailable case exactly zero.
        attention = score.masked_fill(~allowed, -1e4).softmax(-1)*allowed
        attention = attention/attention.sum(-1,keepdim=True).clamp_min(1e-8)
        bank_context = (attention[:,:,:,None]*self.value(kv)).sum(2)
        p = self.peer(peers)
        g = self.global_context(global_features)
        fused = self.fusion(torch.cat((idx,bank_context,p,g,history_valid.float()[:,:,None]),dim=-1))
        fused = fused*history_valid[:,:,None]
        # GRU receives zero at missing snapshots; the gap mask is not imputed.
        seq,_ = self.temporal(fused)
        raw = self.candle(candle.transpose(1,2)).squeeze(-1)
        state = self.state(torch.cat((seq[:,-1],raw),dim=-1))
        return state, attention

    def forward(self, candle, technical, banks, bank_valid, peers, global_features, history_valid):
        state, attention = self.encode(candle, technical, banks, bank_valid, peers, global_features, history_valid)
        h = state[:,None,:]+self.horizon.weight[None,:,:]
        gate = self.router(h).softmax(-1)
        expert = torch.stack([net(h) for net in self.experts],dim=-2)
        z = h+(expert*gate[:,:,:,None]).sum(-2)
        mag = self.magnitude(z)
        return {"movement": self.movement(z).squeeze(-1), "sign": self.sign(z).squeeze(-1),
                "magnitude": torch.cat((mag[:,:,:1], F.softplus(mag[:,:,1:])),dim=-1),
                "passage": self.passage(z), "timing": self.timing(z).squeeze(-1).sigmoid(),
                "gate": gate, "bank_attention": attention}


def masked_mean(value, mask, weights):
    w = weights.float()[:,None]*mask
    support = w.sum(0)
    mean = (value.float()*w).sum(0)/support.clamp_min(1e-8)
    return (mean*(support>0)).sum()/(support>0).sum().clamp_min(1)


def joint_loss(out, classes, targets, observed, passage, passage_valid, timing, weights):
    """Joint masked objectives. Targets use return bps / 10 and time / horizon."""
    material = observed & (classes != 1)
    movement = F.binary_cross_entropy_with_logits(out["movement"].float(),(classes!=1).float(),reduction="none")
    sign = F.binary_cross_entropy_with_logits(out["sign"].float(),(classes==2).float(),reduction="none")
    magnitude = (out["magnitude"].float()-targets).abs().mean(-1)
    event = F.cross_entropy(out["passage"].float().transpose(1,2),passage,reduction="none")
    time = (out["timing"].float()-timing).abs()
    hit = passage_valid & (passage != 1)
    components = {"movement": masked_mean(movement,observed,weights),
                  "sign": masked_mean(sign,material,weights),
                  "magnitude": masked_mean(magnitude,observed,weights),
                  "passage": masked_mean(event,passage_valid,weights),
                  "timing": masked_mean(time,hit,weights)}
    # Discourage collapse of all latent routing mass to one expert without
    # forcing named market regimes or uniform routing on each example.
    w = observed.float()*weights[:,None]
    mass = (out["gate"].float()*w[:,:,None]).sum((0,1))/w.sum().clamp_min(1e-8)
    balance = (mass*(mass*out["gate"].shape[-1]).clamp_min(1e-8).log()).sum()
    loss = (components["movement"]+components["sign"]+.5*components["magnitude"]+
            .75*components["passage"]+.25*components["timing"]+.01*balance)
    return loss,components
