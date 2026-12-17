# Synthetic patient charts

**All files here are SYNTHETIC.** They were hand-written in a Synthea-like style for this
demo and describe no real person. They are not FHIR resources and the project makes no
HIPAA or FHIR claims. Every chart carries `"_synthetic": true`; code that loads charts should
refuse any file without it.

| File | Requested procedure | Expected path (for later phases) |
|---|---|---|
| patient_001.json | Lumbar spine MRI (72148) | likely approve |
| patient_002.json | Knee arthroscopy (29881) | pend for physical-therapy history |
| patient_003.json | GLP-1 agonist (J3490) | pend for recent HbA1c |
| patient_004.json | Home sleep study (95806) | likely approve |
| patient_005.json | Experimental gene therapy (0000T) | likely deny |
