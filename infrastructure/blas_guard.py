"""Bootstrap guard imported before numpy/pandas to cap BLAS thread pools."""

from infrastructure.interpreter_tuning import configure_single_thread_blas

configure_single_thread_blas()
