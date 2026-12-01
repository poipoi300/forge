# Claude Code with pstack on validation

Both arms scored **1.00 trajectory quality**. All eight trajectories
completed and passed their six hidden cases. The paired treatment effect
(pstack minus control) and the observed family-level standard deviation both
equaled **0.00**. With both arms at the scoring ceiling, the comparator left
the confidence interval, family target, and winner unset. USD per attempted
task was unknown in both arms.

This establishes that the paired evaluation can run end to end. The scoring
ceiling leaves arm equivalence undetermined. A confirmation plan requires a
positive paired standard deviation from a validation pilot. The relay's
request limits were tightened after collection. The saved results all report
the intended model and zero server-side web calls.

The pilot used two fresh, private, verifiable validation families, two
independent repeats per family and arm, and the full one-step trajectory.
The arms used Claude Code 2.1.332, model `claude-haiku-5-5`, medium effort,
and a 24-turn limit. Treatment loaded
[pstack at `eb55343`](https://github.com/cursor/plugins/tree/eb55343ae3a4756eb49fee9367d1e870992414b4/harness/pstack/claude-code).
The prespecified sizing inputs were a 0.10 target effect, 0.02 minimum
effect, 0.05 alpha, and 0.80 target power.

| Task family | Control run IDs | pstack run IDs |
| --- | --- | --- |
| Donation lot allocation | `2bcf2b6a-06db-40c5-97ec-0d3d01a85eb6`<br>`a4ebf36f-939a-4ca0-a140-bb85b3bc05bc` | `721b3cf8-67c5-4aef-b278-7287b65efaf7`<br>`11d6df93-4e54-46d0-aba3-c4e38637c933` |
| Window coverage audit | `32b97c77-0462-4983-b0c0-444e2a68f185`<br>`549bba2e-f0b0-45fe-9f53-afa0029c2e10` | `5a46e4a7-1342-466e-9963-09e9b4aafdc4`<br>`dd5de459-d3db-456b-88aa-104c095fdc2d` |

- Comparison plan SHA-256 `2d90a4fa35896f79b4c5e2ab54b60fc4c4f14a8e0667ca7af126e8acf65fabe2`
- Validation split SHA-256 `3b73d17c4de137ac4a1fa161af5a042c49dc28de9655a1c8aa94d8a1187f5b12`
- Evaluator bundle SHA-256 `d80c7c6030f9e065923b6573e21a6f0f5730c69a45f8ee81727f79c7d040c624`
