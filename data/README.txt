Put dataset files here.

MTSamples / "Medical Transcriptions" (Kaggle)
  1. Download it from Kaggle (free account): search "Medical Transcriptions" (dataset by tboyle10).
     Check the licence shown on the dataset page.
  2. Unzip it and save the CSV in this folder as:   mtsamples.csv
  3. Restart:   python app.py
  4. In the page, change "Data source" to "MTSamples: Medical Transcriptions (Kaggle)".

Terminal version:   python run_demo.py --mtsamples

Notes
  - The notes are real (de-identified) text, used unchanged.
  - The dataset has no patient identity, so the demo gives each group of notes a made-up patient name.
  - Data files are not included in the project zip.
