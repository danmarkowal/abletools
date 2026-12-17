from setuptools import setup, find_packages


setup(
    name='abletools',
    version='0.1.0',
    package_dir={'': 'src'},
    packages=find_packages(where='src'),
    requires=[
        "psutil",
        "lxml"
    ],
    extras_require={
        # the harness controls Ableton Live through macOS's Accessibility API (pip install -e '.[harness]')
        "harness": [
            "pyobjc-framework-Cocoa",
            "pyobjc-framework-Quartz",
            "pyobjc-framework-ApplicationServices",
        ],
    },
    entry_points={
        'console_scripts': [
            'abletools=abletools.cli:main',
        ],
    },
)
