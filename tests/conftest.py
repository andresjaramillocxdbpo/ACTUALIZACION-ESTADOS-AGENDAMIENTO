import sys
from pathlib import Path

# Las pruebas no tocan la base ni moduloagenda: solo lógica pura.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
