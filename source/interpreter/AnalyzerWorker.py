import logging

import jpype
from PyQt5.QtCore import QThread, pyqtSignal

from source.interpreter.Analyzer import Analyzer


class AnalyzerWorker(QThread):
    """
    Checks a program outside the GUI thread and reports the errors and warnings found.
    The running workers keep a reference to themselves, so the thread outlives an editor closed in the meantime.
    """
    analyzed = pyqtSignal(object)  # [Diagnostic]

    ___RUNNING: set = set()

    def __init__(self, language: str, text: str):
        super().__init__()
        self.___language = language
        self.___text = text
        self.finished.connect(self.___release)

    def start(self, *args):
        AnalyzerWorker.___RUNNING.add(self)
        super().start(*args)

    def ___release(self):
        """ Drops the reference kept while the thread runs """
        AnalyzerWorker.___RUNNING.discard(self)

    def run(self):
        try:
            self.analyzed.emit(Analyzer.analyze(self.___language, self.___text))
        except Exception as error:
            # PyQt aborts the application if an exception leaves QThread.run.
            logging.getLogger(__name__).warning("Code analysis failed: %s", error)
        finally:
            if jpype.isJVMStarted():
                jpype.java.lang.Thread.detach()
