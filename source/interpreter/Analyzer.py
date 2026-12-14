import logging

from source.interpreter.Diagnostics import Diagnostic, parseDiagnostics
from source.interpreter.Interpreter import _JavaInterpreterInterface


class Analyzer:
    """
    Checks a program with the parser of the interpreter, without running it.
    It finds the syntax errors, the semantic errors and the semantic warnings, with the same messages as a run.
    """
    ___UNAVAILABLE: bool = False

    @staticmethod
    def prepare(language: str) -> bool:
        """
        Starts the JVM and loads the parser of the language. It must run on the GUI thread, like the start of a
        program: the thread that starts the JVM has to live as long as the application.
        Returns False if the interpreter cannot start, and from then on the analysis stays off.
        """
        if Analyzer.___UNAVAILABLE:
            return False
        try:
            _JavaInterpreterInterface.parser_class(language)
        except Exception as error:
            Analyzer.___UNAVAILABLE = True
            logging.getLogger(__name__).warning("Code analysis is off, the interpreter cannot start: %s", error)
            return False
        return True

    @staticmethod
    def analyze(language: str, text: str) -> list[Diagnostic]:
        """ Returns the errors and warnings of a program. The parser of the language must be ready (see prepare). """
        result = _JavaInterpreterInterface.parser_class(language)().parseString(text)
        problems = (result.getParserErrors(), result.getSemanticErrors(), result.getSemanticWarnings())
        messages = [str(problem.getFormattedMessage()) for group in problems for problem in group]
        return parseDiagnostics("\n".join(messages))
